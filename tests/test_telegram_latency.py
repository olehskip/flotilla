"""Focused tests for Telegram keep-alive pooling, fast interactive acks/cleanups, event-driven log wake, and reset retry."""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flotilla.safety import telegram as tg_mod
from flotilla.safety.telegram import TelegramError, call_api
from tests.telegram_fixtures import CHAT, TOKEN
from tests.test_telegram_tidy import (
    _drain_queue,
    _inproc_telegram,
    _make_event_for_kind,
    _seed_session,
)


class _KeepAliveTelegramServer:
    """Minimal HTTP/1.1 Bot API server tracking TCP connections and scripted drops."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.connections: list[tuple[str, int]] = []
        self.calls: list[str] = []
        self.close_after_next = False
        self.drop_next_request = False
        self.client_sockets: list = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                method = self.path.rsplit("/", 1)[-1]
                with owner.lock:
                    if self.client_address not in owner.connections:
                        owner.connections.append(self.client_address)
                    if self.connection not in owner.client_sockets:
                        owner.client_sockets.append(self.connection)
                    drop = owner.drop_next_request
                    owner.drop_next_request = False
                    close_after = owner.close_after_next
                    owner.close_after_next = False
                    owner.calls.append(method)
                if drop:
                    self.close_connection = True
                    return
                body = json.dumps({"ok": True, "result": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if close_after:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                else:
                    self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.01),
            daemon=True,
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_call_api_reuses_keepalive_and_retries_stale_socket_once():
    """HTTP/1.1 keep-alive reuses one TCP socket across calls, retries once on stale disconnect, and never retries a fresh drop."""
    srv = _KeepAliveTelegramServer()
    try:
        for _ in range(3):
            assert call_api(srv.url, TOKEN, "getMe", {}, 5.0) is True
        assert len(srv.connections) == 1, srv.connections

        # Drop the next request on the reused pooled connection: call_api retries once on a fresh socket.
        srv.drop_next_request = True
        assert call_api(srv.url, TOKEN, "answerCallbackQuery", {"callback_query_id": "1"}, 5.0) is True
        assert len(srv.connections) == 2, srv.connections

        # Drain the pooled socket by forcing Connection: close, then drop on a fresh connection: must raise without retrying.
        srv.close_after_next = True
        assert call_api(srv.url, TOKEN, "getMe", {}, 5.0) is True
        before_calls = len(srv.calls)
        srv.drop_next_request = True
        with pytest.raises(TelegramError):
            call_api(srv.url, TOKEN, "deleteMessage", {"chat_id": CHAT, "message_id": 1}, 5.0)
        assert len(srv.calls) == before_calls + 1
    finally:
        tg_mod._HTTP_POOL.close_endpoint(srv.url)
        srv.close()


def test_call_api_recovers_when_multiple_idle_pooled_sockets_are_stale():
    """When 2+ idle pooled sockets are closed server-side, retry opens a fresh socket instead of borrowing another stale one."""
    srv = _KeepAliveTelegramServer()
    try:
        # Populate 2 concurrent idle sockets in _HTTP_POOL for srv.url.
        barrier = threading.Barrier(2)
        orig_do_post = srv.server.RequestHandlerClass.do_POST

        def synced_post(handler):
            try:
                barrier.wait(timeout=2.0)
            except threading.BrokenBarrierError:
                pass
            return orig_do_post(handler)

        srv.server.RequestHandlerClass.do_POST = synced_post
        threads = [
            threading.Thread(target=call_api, args=(srv.url, TOKEN, "getMe", {}, 5.0))
            for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        srv.server.RequestHandlerClass.do_POST = orig_do_post
        assert len(srv.connections) == 2

        # Close every server-side socket so BOTH idle pooled connections are stale.
        for sock in list(srv.client_sockets):
            try:
                sock.shutdown(2)
            except OSError:
                pass
            sock.close()
        time.sleep(0.05)

        assert (
            call_api(
                srv.url, TOKEN, "answerCallbackQuery", {"callback_query_id": "2"}, 5.0
            )
            is True
        )
        assert len(srv.connections) == 3
    finally:
        tg_mod._HTTP_POOL.close_endpoint(srv.url)
        srv.close()


def test_fast_methods_jump_send_cooldown_while_send_messages_stay_paced():
    """answerCallbackQuery, deleteMessage, and editMessageText bypass the sendMessage cooldown while sendMessage stays paced."""

    async def scenario():
        with _inproc_telegram(send_seconds=1.2) as (_server, telegram, fake):
            sender = asyncio.create_task(telegram.send_queue())
            try:
                telegram._send(CHAT, "First paced alert", "Alerts")
                telegram._send(CHAT, "Second paced alert", "Alerts")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not fake.sent(CHAT):
                    await asyncio.sleep(0.01)
                assert len(fake.sent(CHAT)) == 1

                # While send_queue is waiting out the 1.2 s cooldown before the second sendMessage,
                # fire an interactive callback ack and enqueue delete + edit cleanups.
                t0 = time.monotonic()
                telegram._ack(
                    {
                        "id": "cb-fast",
                        "message": {"chat": {"id": CHAT}, "message_id": 500},
                    },
                    "OK",
                )
                telegram.enqueue(
                    "deleteMessage",
                    {"chat_id": CHAT, "message_id": 500},
                    cleanup={"message_id": 500, "fallback": None, "user_message": True},
                )
                telegram.enqueue(
                    "editMessageText",
                    {"chat_id": CHAT, "message_id": 501, "text": "Closed"},
                )

                fast_deadline = t0 + 0.6
                while time.monotonic() < fast_deadline and not (
                    fake.of("answerCallbackQuery")
                    and fake.of("deleteMessage")
                    and fake.of("editMessageText")
                ):
                    await asyncio.sleep(0.01)
                elapsed_fast = time.monotonic() - t0
                assert fake.of("answerCallbackQuery"), "ack did not finish during send cooldown"
                assert fake.of("deleteMessage"), "deleteMessage did not jump send cooldown"
                assert fake.of("editMessageText"), "editMessageText did not jump send cooldown"
                assert elapsed_fast < 0.6, elapsed_fast
                # Second sendMessage must still be paced behind the first.
                assert len(fake.sent(CHAT)) == 1

                second_deadline = time.monotonic() + 5.0
                while time.monotonic() < second_deadline and len(fake.sent(CHAT)) < 2:
                    await asyncio.sleep(0.01)
                sent = fake.sent(CHAT)
                assert len(sent) == 2
                assert sent[1]["t"] - sent[0]["t"] >= 1.0, [c["t"] for c in sent]
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)

    asyncio.run(scenario())


def test_callback_ack_completes_while_slow_send_is_in_flight():
    """answerCallbackQuery executes concurrently and does not block behind a slow in-flight sendMessage."""

    async def scenario():
        with _inproc_telegram(send_seconds=0.0) as (_server, telegram, fake):
            release = threading.Event()
            fake.hold_send = ("Slow in-flight alert", release)
            sender = asyncio.create_task(telegram.send_queue())
            try:
                telegram._send(CHAT, "Slow in-flight alert", "Alerts")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not fake.sent(CHAT):
                    await asyncio.sleep(0.01)
                assert len(fake.sent(CHAT)) == 1
                assert len(fake.delivered) == 0

                t0 = time.monotonic()
                telegram._ack(
                    {
                        "id": "cb-concurrent",
                        "message": {"chat": {"id": CHAT}, "message_id": 600},
                    },
                    "Applied",
                )
                ack_deadline = t0 + 0.6
                while time.monotonic() < ack_deadline and not fake.of("answerCallbackQuery"):
                    await asyncio.sleep(0.01)
                assert fake.of("answerCallbackQuery"), "ack blocked behind in-flight sendMessage"
                assert len(fake.delivered) == 0, "sendMessage should still be held"
            finally:
                release.set()
                await asyncio.sleep(0.02)
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                await _drain_queue(telegram)

    asyncio.run(scenario())


def test_watch_log_wakes_immediately_on_event_append():
    """watch_log reacts immediately to EventLog.append instead of waiting for WATCH_SECONDS."""
    saved_watch = tg_mod.WATCH_SECONDS
    tg_mod.WATCH_SECONDS = 10.0
    try:
        async def scenario():
            with _inproc_telegram(send_seconds=0.0) as (server, telegram, _fake):
                sid = _seed_session(server, "w1", sid="sid-w1")
                telegram.cursor = len(server.log.events)
                watcher = asyncio.create_task(telegram.watch_log())
                try:
                    await asyncio.sleep(0.02)
                    t0 = time.monotonic()
                    ev = _make_event_for_kind(server, "question", sid, 1)
                    server.log.append(ev)
                    deadline = t0 + 0.8
                    while time.monotonic() < deadline and not telegram.queue:
                        await asyncio.sleep(0.01)
                    assert telegram.queue, "watch_log did not wake on EventLog.append"
                    assert time.monotonic() - t0 < 0.8
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                assert telegram._log_wake.set not in server.log._listeners

        asyncio.run(scenario())
    finally:
        tg_mod.WATCH_SECONDS = saved_watch


def test_poll_updates_fast_first_retry_on_connection_reset():
    """A single getUpdates connection reset retries after POLL_RESET_SECONDS; consecutive errors back off normally."""
    saved_reset = tg_mod.POLL_RESET_SECONDS
    tg_mod.POLL_RESET_SECONDS = 0.05
    try:
        async def scenario():
            with _inproc_telegram(fast_backoff=0.4, send_seconds=0.0) as (
                _server,
                telegram,
                _fake,
            ):
                times: list[float] = []
                done = asyncio.Event()

                async def fake_call(method, params, timeout=10.0):
                    assert method == "getUpdates"
                    times.append(time.monotonic())
                    attempt = len(times)
                    if attempt in (1, 2):
                        raise TelegramError(
                            "getUpdates: [Errno 104] Connection reset by peer"
                        )
                    done.set()
                    await asyncio.sleep(1.0)
                    return []

                telegram.call = fake_call  # type: ignore[method-assign]
                poller = asyncio.create_task(telegram.poll_updates())
                try:
                    await asyncio.wait_for(done.wait(), timeout=2.0)
                finally:
                    poller.cancel()
                    await asyncio.gather(poller, return_exceptions=True)

                assert len(times) >= 3, times
                first_gap = times[1] - times[0]
                second_gap = times[2] - times[1]
                assert first_gap < 0.25, first_gap
                assert second_gap >= 0.35, second_gap

        asyncio.run(scenario())
    finally:
        tg_mod.POLL_RESET_SECONDS = saved_reset
