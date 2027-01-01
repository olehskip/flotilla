"""Route Telegram notifications to the private forum and accept input from its approved user."""

import asyncio
import http.client
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from flotilla.coordination.alert_types import AGENT_ALERT as AGENT_ALERT  # noqa: PLC0414 - public re-export
from flotilla.coordination.alert_types import (
    ALERT_SPECS,
    DEFAULT_KINDS,
    INTRUDER,
    MANAGER_APPROVALS,
)
from flotilla.coordination.alerts import (
    DEFAULT_PERMISSION_OPTIONS,
    DRIVER_SOURCE,
    open_alerts,
    raise_alert,
    resolve_permission_choice,
)
from flotilla.coordination.interactive_requests import driver_options
from flotilla.coordination.messages import epoch
from flotilla.coordination.sends import normalized
from flotilla.infra.persistence import atomic_write
from flotilla.infra.timing import seconds
from flotilla.log import _pick, format_ts, is_observed
from flotilla.safety import telegram_commands as commands
from flotilla.sdk import is_sdk
from flotilla.telemetry.alarm_base import seen_events

if TYPE_CHECKING:
    from flotilla.server import Config, Server
logger = logging.getLogger(__name__)

API = "https://api.telegram.org"
TOKEN_NAME = "FLOTILLA_TELEGRAM_TOKEN"
POLL_SECONDS = seconds("FLOTILLA_TELEGRAM_POLL_SECONDS", 30)
# How long a request may take beyond its long poll before it counts as failed.
HTTP_SLACK_SECONDS = 10
SEND_SECONDS = seconds("FLOTILLA_TELEGRAM_SEND_SECONDS", 1)
BACKOFF_FIRST_SECONDS = seconds("FLOTILLA_TELEGRAM_BACKOFF_SECONDS", 2)
BACKOFF_MAX_SECONDS = 300
POLL_RESET_SECONDS = 0.2
DELETE_RETRIES = 3
WATCH_SECONDS = seconds("FLOTILLA_TELEGRAM_WATCH_SECONDS", 1)
_KEEPALIVE_TTL_SECONDS = 30.0
_KEEPALIVE_MAX_IDLE = 4
_FAST_METHODS = frozenset(
    (
        "answerCallbackQuery",
        "deleteMessage",
        "editMessageText",
        "editMessageReplyMarkup",
    )
)
_STALE_KEEPALIVE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    BrokenPipeError,
)
_RESET_DETAIL_MARKERS = (
    "connection reset",
    "remote end closed",
    "broken pipe",
    "errno 104",
)
TEXT_CHARS = 500
# Telegram allows 4096; the rest leaves room for the "Answered" edit.
QUESTION_CHARS = 3500
TELEGRAM_MAX_CHARS = 4096
PROMPT_CHARS = 200
BUTTONS = 10
BUTTONS_PER_ROW = 5
EMPTY_MARKUP = {"inline_keyboard": []}
REQUEST_SECONDS = 3600
# Service messages can also carry a sender and date.
MESSAGE_CONTENT = frozenset(
    (
        "text",
        "photo",
        "video",
        "audio",
        "document",
        "voice",
        "video_note",
        "sticker",
        "animation",
        "contact",
        "location",
        "venue",
        "poll",
        "dice",
        "game",
        "paid_media",
        "story",
        "checklist",
    )
)
INTRUDER_SECONDS = 3600
INTRUDER_CHARS = 100
QUESTIONS_KEPT = 200
MUTE_MORNING_HOUR = 8
RESOURCE_ATTRIBUTION_SECONDS = 5
KINDS = DEFAULT_KINDS
MUTES = ("1h", "tomorrow", "off")
WAITING = "Waiting for approval on the flotilla board."
LINKED = "Linked to flotilla."
REPLY_HINT = "Reply to this message to answer in your own words"
OTHER = "other"
DISMISS = "dismiss"
CONTINUE_PREFIX = "continue:"
MANAGER_DECISION_PREFIX = "ma:"
MANAGER_CONTROL_DECISION_PREFIX = "mgr:"


class TelegramError(Exception):
    """A failed Bot API call, with the HTTP or Telegram error code when there is one; its text never holds the token."""

    def __init__(self, text: str, code: int | None = None):
        super().__init__(text)
        self.code = code


CHAT_ID_NAME = "FLOTILLA_TELEGRAM_CHAT_ID"


def read_chat_id(config: "Config") -> int | None:
    from flotilla.infra.local_env import parse_env_lines

    raw = os.environ.get(CHAT_ID_NAME, "").strip()
    if not raw:
        try:
            lines = (config.home / ".env").read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        raw = parse_env_lines(lines).get(CHAT_ID_NAME, "")
    try:
        chat_id = int(raw.strip())
    except ValueError:
        return None
    return chat_id if chat_id < 0 else None


def read_token(config: "Config") -> str | None:
    token = os.environ.get(TOKEN_NAME)
    if token:
        return token
    try:
        lines = (config.home / ".env").read_text().splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        key, equals, value = line.strip().removeprefix("export ").partition("=")
        if equals and key.strip() == TOKEN_NAME:
            return value.strip().strip("'\"") or None
    return None


class _HttpPool:
    """Thread-safe HTTP/1.1 keep-alive connection pool per (scheme, host, port)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: dict[
            tuple[str, str, int], deque[tuple[http.client.HTTPConnection, float]]
        ] = {}

    def borrow(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        *,
        fresh: bool = False,
    ) -> tuple[http.client.HTTPConnection, bool]:
        if not fresh:
            key = (scheme, host, port)
            now = time.monotonic()
            with self._lock:
                bucket = self._idle.get(key)
                while bucket:
                    conn, last_used = bucket.pop()
                    if not bucket:
                        self._idle.pop(key, None)
                    if (
                        conn.sock is not None
                        and now - last_used <= _KEEPALIVE_TTL_SECONDS
                    ):
                        conn.timeout = timeout
                        try:
                            conn.sock.settimeout(timeout)
                            return conn, True
                        except OSError:
                            pass
                    conn.close()
        cls = (
            http.client.HTTPSConnection
            if scheme == "https"
            else http.client.HTTPConnection
        )
        return cls(host, port, timeout=timeout), False

    def release(
        self, scheme: str, host: str, port: int, conn: http.client.HTTPConnection
    ) -> None:
        key = (scheme, host, port)
        now = time.monotonic()
        evicted: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._idle.setdefault(key, deque())
            if len(bucket) >= _KEEPALIVE_MAX_IDLE:
                evicted, _ = bucket.popleft()
            bucket.append((conn, now))
        if evicted is not None:
            evicted.close()

    def close_endpoint(self, base: str) -> None:
        """Close and drop idle pooled connections for the given API base URL."""
        parsed = urllib.parse.urlsplit(base)
        scheme = parsed.scheme.lower()
        if not parsed.hostname or scheme not in ("http", "https"):
            return
        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, parsed.hostname, port)
        with self._lock:
            bucket = self._idle.pop(key, None)
        if bucket:
            for conn, _ in bucket:
                conn.close()


_HTTP_POOL = _HttpPool()


def _call_api_urllib(
    base: str, token: str, method: str, payload: bytes, timeout: float
) -> tuple[int, str, bytes]:
    request = urllib.request.Request(
        f"{base}/bot{token}/{method}",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.reason, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.reason, error.read()


def _call_api_pooled(
    parsed: urllib.parse.SplitResult,
    token: str,
    method: str,
    payload: bytes,
    timeout: float,
) -> tuple[int, str, bytes]:
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    path = f"{parsed.path.rstrip('/')}/bot{token}/{method}"
    headers = {
        "Content-Type": "application/json",
        "Connection": "keep-alive",
        "Content-Length": str(len(payload)),
    }
    for attempt in range(2):
        conn, reused = _HTTP_POOL.borrow(
            scheme, host, port, timeout, fresh=attempt > 0
        )
        try:
            conn.request("POST", path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status, reason = response.status, response.reason
            if response.will_close:
                conn.close()
            else:
                _HTTP_POOL.release(scheme, host, port, conn)
            return status, reason, raw
        except _STALE_KEEPALIVE_ERRORS:
            conn.close()
            if not reused:
                raise
        except Exception:
            conn.close()
            raise
    raise AssertionError("unreachable")


def call_api(base: str, token: str, method: str, params: dict, timeout: float):
    payload = json.dumps(params).encode()
    parsed = urllib.parse.urlsplit(base)
    scheme = parsed.scheme.lower()
    use_proxy = bool(urllib.request.getproxies().get(scheme))
    try:
        if use_proxy or scheme not in ("http", "https") or not parsed.hostname:
            status, reason, raw = _call_api_urllib(base, token, method, payload, timeout)
        else:
            status, reason, raw = _call_api_pooled(
                parsed, token, method, payload, timeout
            )
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise TelegramError(f"{method}: {error}".replace(token, "<token>")) from None
    if status >= 400:
        try:
            description = json.loads(raw).get("description")
        except (ValueError, AttributeError):
            description = None
        text = f"{method}: HTTP {status} {description or reason}"
        raise TelegramError(text.replace(token, "<token>"), status) from None
    try:
        body = json.loads(raw)
    except ValueError as error:
        raise TelegramError(f"{method}: {error}".replace(token, "<token>")) from None
    if not body.get("ok"):
        text = f"{method}: {body.get('description')}"
        raise TelegramError(text.replace(token, "<token>"), body.get("error_code"))
    return body["result"]


async def in_thread(function, *args):
    """Return function(*args) run in a daemon thread, so that a long poll in flight never holds up the process's exit."""
    future = Future()
    future.set_running_or_notify_cancel()

    def run() -> None:
        try:
            future.set_result(function(*args))
        except Exception as error:  # noqa: BLE001 - delivered to the awaiting caller
            future.set_exception(error)

    threading.Thread(target=run, daemon=True).start()
    return await asyncio.wrap_future(future)


def mute_until(mute: str, now: datetime) -> str | None:
    if mute == "off":
        return None
    if mute == "1h":
        end = now + timedelta(hours=1)
    else:
        local = now.astimezone()
        end = local.replace(hour=MUTE_MORNING_HOUR, minute=0, second=0, microsecond=0)
        if end <= local:
            end += timedelta(days=1)
    return format_ts(end.astimezone(UTC))


def _prompt(alert, source):
    """Extract the fields common to SDK and driver questions."""
    data = alert.get("data") or {}
    if alert.get("kind") != "question" or data.get("source") != source:
        return None
    qid = data.get("driver_question_id") if source is not None else None
    qid = qid or data.get("tool_use_id")
    if not isinstance(qid, str) or not qid:
        return None
    return {
        "alert_id": alert["id"],
        "id": qid,
        "session_id": alert.get("session"),
        "questions": [q for q in data.get("questions") or [] if isinstance(q, dict)],
    }


def driver_question(alert: dict) -> dict | None:
    data = alert.get("data") or {}
    kind = data.get("kind")
    if kind not in ("permission", "question") or not (
        prompt := _prompt(alert, DRIVER_SOURCE)
    ):
        return None
    raw_questions = prompt["questions"]
    first = raw_questions[0] if raw_questions else {}
    options = list(driver_options(first))
    if kind == "permission" and not options:
        options = [
            {"label": label, "optionId": option_id, "kind": choice}
            for label, option_id, choice in DEFAULT_PERMISSION_OPTIONS
        ]
    allow_other = kind != "permission" and (
        not options or bool(first.get("allowOther"))
    )
    return {
        **prompt,
        "kind": kind,
        "question": str(first.get("question") or alert.get("text") or ""),
        "options": options,
        "allow_other": allow_other,
        "multi": len(raw_questions) > 1,
        "escalated_from": data.get("escalated_from"),
        "escalated_from_name": data.get("escalated_from_name"),
        "escalated_reason": data.get("escalated_reason"),
    }


def ask_tool_question(server: "Server", alert: dict) -> dict | None:
    prompt = _prompt(alert, None)
    if not prompt or not prompt["questions"]:
        return None
    session_id = prompt["session_id"]
    if not isinstance(session_id, str) or not session_id:
        return None
    name = server.log.name_of(session_id)
    session = server.log.board["sessions"].get(name) if name is not None else None
    return prompt if session is not None and is_sdk(session) else None


def driver_permission_question(alert: dict) -> dict | None:
    prompt = driver_question(alert)
    if prompt is None or prompt["kind"] != "permission":
        return None
    return _pick(prompt, "alert_id id session_id question options")


def _card_options(card: dict) -> list[tuple[str, str, str | None]]:
    return [
        (option["label"], option["optionId"], option["kind"])
        for option in driver_options(card, legacy=True)
    ]


def ask_user_question(alert: dict) -> dict | None:
    data = alert["data"]
    if alert["kind"] != "question" or data.get("source") != "flotilla":
        return None
    return {
        "id": data["question_id"],
        "question": alert["text"],
        "options": list(data.get("options") or []),
    }


def fit(head: str, middle: str, tail: str) -> str:
    room = QUESTION_CHARS - len(head) - len(tail)
    if len(middle) > room:
        middle = middle[: room - 1] + "…"
    return head + middle + tail


def _edit_text_with_outcome(card_text: str, outcome: str) -> str:
    suffix = f"\n\n{outcome}"
    room = TELEGRAM_MAX_CHARS - len(suffix)
    if len(card_text) > room:
        card_text = card_text[: max(0, room - 1)] + "…"
    return card_text + suffix


def _next_question(prompt, collected):
    """Find the first unanswered question across copies of an SDK prompt."""
    for index, question in enumerate(prompt["questions"]):
        if str(question.get("question") or "") not in collected:
            return index
    return None


def _option_lines(options, descriptions=True):
    """Render the same numbered choices on interactive and read-only cards."""
    for number, option in enumerate(options, 1):
        description = option.get("description") if descriptions else None
        suffix = f" — {description}" if description else ""
        yield f"{number}. {option.get('label')}{suffix}"


def ask_tool_text(questions: list[dict]) -> str:
    return "\n\n".join(
        "\n".join([str(q.get("question")), *_option_lines(q.get("options") or [])])
        for q in questions
    )


async def answer_question(
    server: "Server", question_id: str, answer: str, telegram_message: dict[str, int]
) -> bool:
    from flotilla import control
    from flotilla.coordination import questions

    try:
        async with server.lock:
            questions.answer(
                server, question_id, answer, telegram_message=telegram_message
            )
    except (control.Unknown, control.Refused):
        return False
    return True


def _sender(user):
    """Describe the sender consistently for link requests and intruder alerts."""
    name = " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
    return {"user_id": user["id"], "username": user.get("username"), "name": name}


def _origin(message):
    return {"chat_id": message["chat"]["id"], "message_id": message["message_id"]}


def _button(text, data):
    return {"text": text, "callback_data": data}


def _heading(tag, name):
    return f"[{tag}] {name}\n" if name else f"[{tag}]\n"


_DRIVER_CARDS = ("permission", "question", "ask_tool")


class Telegram:
    """Persist linked accounts and cards. Pending requests and intruder throttles stay in memory."""

    def __init__(self, server: "Server"):
        self.server = server
        self.token = read_token(server.config)
        self.forum_id = read_chat_id(server.config)
        self.api = os.environ.get("FLOTILLA_TELEGRAM_API", API).rstrip("/")
        self.path: Path = server.config.state / "telegram.json"
        self.state = self.load()
        self.requests: dict[int, dict] = {}
        self.ignored = 0
        self.intruders: dict[int, float] = {}
        self.queue: deque[dict] = deque()
        self.wake = asyncio.Event()
        self._log_wake = asyncio.Event()
        self._last_send_at: float | None = None
        self._ack_tasks: set[asyncio.Task] = set()
        self.cursor = len(server.log.events)
        self.offset: int | None = None
        self.errors: dict[str, str] = {}

    @property
    def enabled(self) -> bool:
        return self.token is not None and self.forum_id is not None

    def load(self) -> dict:
        try:
            saved = json.loads(self.path.read_text())
        except FileNotFoundError:
            saved = {}
        linked = saved.get("linked")
        if linked is not None and (
            self.forum_id is None or linked["chat_id"] != self.forum_id
        ):
            linked = None
        return {
            "linked": linked,
            "topics": saved.get("topics", {}),
            "kinds": {**KINDS, **saved.get("kinds", {})},
            "muted_until": saved.get("muted_until"),
            "blocked": saved.get("blocked", []),
            "questions": saved.get("questions", {}) if linked else {},
            "ask_tool_answers": saved.get("ask_tool_answers", {}) if linked else {},
            "manager_cards": saved.get("manager_cards", {}) if linked else {},
            "secret_cards": saved.get("secret_cards", {}) if linked else {},
        }

    def save(self) -> None:
        atomic_write(self.path, json.dumps(self.state), mode=0o600)

    def view(self) -> dict:
        self.expire()
        return {
            "enabled": self.enabled,
            "linked": self.state["linked"],
            "pending": list(self.requests.values()),
            "kinds": self.state["kinds"],
            "muted_until": self.muted_until(),
            "ignored": self.ignored,
        }

    def muted_until(self) -> str | None:
        until = self.state["muted_until"]
        return until if until and epoch(until) > time.time() else None

    def expire(self) -> None:
        now = time.time()
        self.requests = {
            chat_id: request
            for chat_id, request in self.requests.items()
            if now - epoch(request["ts"]) < REQUEST_SECONDS
        }

    def set_kinds(self, kinds: dict[str, bool]) -> None:
        self.state["kinds"].update(kinds)
        self.save()

    def mute(self, until: str | None) -> None:
        self.state["muted_until"] = until
        self.save()

    def take_request(self, chat_id: int, request_id: str) -> dict:
        self.expire()
        if self.requests[chat_id]["request_id"] != request_id:
            raise KeyError(chat_id)
        return self.requests.pop(chat_id)

    def approve(self, chat_id: int, request_id: str) -> dict:
        request = self.take_request(chat_id, request_id)
        self._link(_pick(request, "chat_id user_id username name"))
        self._send(chat_id, LINKED, request.get("message_thread_id"))
        return self.view()

    def reject(self, chat_id: int, request_id: str) -> dict:
        self.take_request(chat_id, request_id)
        return self.view()

    def unlink(self) -> dict:
        self._link(None)
        return self.view()

    def _link(self, account):
        """Discard the previous account's pending sends and saved cards."""
        linked = self.state["linked"]
        if linked is not None:
            self.queue = deque(
                item
                for item in self.queue
                if item["params"].get("chat_id") != linked["chat_id"]
            )

        self.state.update(
            linked=account,
            questions={},
            ask_tool_answers={},
            manager_cards={},
            secret_cards={},
        )
        self.save()

    def block(self, user_id: int) -> dict:
        if user_id not in self.state["blocked"]:
            self.state["blocked"].append(user_id)
            self.save()
        if events := seen_events(*open_alerts(self.server, INTRUDER, user_id=user_id)):
            self.server.log.append_many(events)
        return self.view()

    async def run(self) -> None:
        menu = [
            {"command": name, "description": description}
            for name, _, description in commands.COMMANDS
        ]
        self.enqueue("setMyCommands", {"commands": menu})
        try:
            await asyncio.gather(
                self.poll_updates(), self.send_queue(), self.watch_log()
            )
        finally:
            for task in list(self._ack_tasks):
                task.cancel()
            if self._ack_tasks:
                await asyncio.gather(*list(self._ack_tasks), return_exceptions=True)
            _HTTP_POOL.close_endpoint(self.api)

    def failed(self, where: str, error: Exception) -> None:
        text = str(error)
        if self.errors.get(where) != text:
            logger.warning("telegram %s failed: %s", where, text)
        self.errors[where] = text

    def recovered(self, where: str) -> None:
        if self.errors.pop(where, None) is not None:
            logger.warning("telegram %s works again", where)

    async def call(
        self, method: str, params: dict, timeout: float = HTTP_SLACK_SECONDS
    ):
        return await in_thread(call_api, self.api, self.token, method, params, timeout)

    async def poll_updates(self) -> None:
        backoff = BACKOFF_FIRST_SECONDS
        consecutive_errors = 0
        while True:
            params = {
                "timeout": POLL_SECONDS,
                "allowed_updates": ["message", "callback_query", "my_chat_member"],
            }
            if self.offset is not None:
                params["offset"] = self.offset
            try:
                updates = await self.call(
                    "getUpdates", params, POLL_SECONDS + HTTP_SLACK_SECONDS
                )
            except TelegramError as error:
                self.failed("getUpdates", error)
                consecutive_errors += 1
                detail = str(error).lower()
                if (
                    consecutive_errors == 1
                    and error.code is None
                    and any(marker in detail for marker in _RESET_DETAIL_MARKERS)
                ):
                    await asyncio.sleep(min(POLL_RESET_SECONDS, BACKOFF_FIRST_SECONDS))
                else:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, BACKOFF_MAX_SECONDS)
                continue
            self.recovered("getUpdates")
            backoff = BACKOFF_FIRST_SECONDS
            consecutive_errors = 0
            for update in updates:
                self.offset = update["update_id"] + 1
                try:
                    await self.handle(update)
                except Exception as error:
                    if self.errors.get("update") != repr(error):
                        logger.exception("telegram update failed; updates go on")
                    self.errors["update"] = repr(error)

    async def handle(self, update: dict) -> None:
        """Check both forum and sender before handling commands, replies or callbacks."""
        message = update.get("message")
        callback = update.get("callback_query")
        membership = update.get("my_chat_member")
        if membership is not None:
            chat, user = membership["chat"], membership["from"]
            new = membership["new_chat_member"]
            joined = new["status"] in ("member", "administrator") or (
                new["status"] == "restricted" and new.get("is_member")
            )
            if chat["id"] == self.forum_id or chat["type"] == "private":
                return
            if (
                membership["old_chat_member"]["status"] not in ("left", "kicked")
                or not joined
            ):
                return
        elif message is not None:
            chat, user = message["chat"], message.get("from")
        elif callback is not None:
            chat, user = (callback.get("message") or {}).get("chat"), callback["from"]
        else:
            return

        linked = self.state["linked"]
        if (
            chat
            and self.forum_id is not None
            and chat["id"] == self.forum_id
            and chat["type"] == "supergroup"
        ):
            if message is not None and (
                message.get("sender_chat") or MESSAGE_CONTENT.isdisjoint(message)
            ):
                return
            if not user or user.get("is_bot"):
                return
            if linked is None:
                if message is not None:
                    self.request(
                        chat, user, message["date"], message.get("message_thread_id")
                    )
                return
            if user["id"] == linked["user_id"]:
                if callback is not None:
                    await self.press(callback)
                else:
                    await self.reply(message)
                return
        self.ignored += 1
        if user is not None:
            self.intruder(user, chat, message, callback)

    def request(
        self, chat: dict, user: dict, date: int, thread: int | None = None
    ) -> bool:
        self.expire()
        if time.time() - date >= REQUEST_SECONDS or self.requests:
            return False
        self.requests[chat["id"]] = {
            "request_id": secrets.token_urlsafe(16),
            "chat_id": chat["id"],
            **_sender(user),
            "first_name": user.get("first_name"),
            "ts": format_ts(datetime.fromtimestamp(date, UTC)),
        }
        if thread is not None:
            self.requests[chat["id"]]["message_thread_id"] = thread
        self._send(chat["id"], WAITING, thread)
        return True

    def intruder(
        self, user: dict, chat: dict | None, message: dict | None, callback: dict | None
    ) -> None:
        now = time.time()
        if (
            user["id"] in self.state["blocked"]
            or now - self.intruders.get(user["id"], 0) < INTRUDER_SECONDS
        ):
            return
        self.intruders[user["id"]] = now
        if callback is not None:
            text = callback.get("data") or ""
            what = f"pressed the button {text}"
        elif message is None:
            text = f"added the bot to chat {chat['id']}"
            what = text
        else:
            text = (message.get("text") or "")[:INTRUDER_CHARS]
            what = f"wrote: {text}"
        data = {
            **_sender(user),
            "chat_id": chat["id"] if chat else None,
            "chat_type": chat["type"] if chat else None,
            "text": text,
        }
        who = f"@{data['username']}" if data["username"] else data["name"]
        raise_alert(
            self.server,
            INTRUDER,
            None,
            f"Telegram user {who} (id {user['id']}) {what}",
            data,
        )

    async def reply(self, message: dict) -> None:
        text = message.get("text") or ""
        replied = message.get("reply_to_message")
        question = (
            self.state["questions"].get(str(replied["message_id"])) if replied else None
        )
        kind = question.get("kind") if question is not None else None
        if text.startswith("/") and kind not in ("question", "ask_tool"):
            command, *args = text.split()
            return await self.command(
                message["chat"]["id"],
                command.partition("@")[0],
                args,
                message.get("message_thread_id"),
            )
        if question is None or not text:
            return
        origin = {
            "chat_id": message["chat"]["id"],
            "message_id": question.get("message_id", replied["message_id"]),
        }
        if kind in _DRIVER_CARDS:
            return await self._answer_driver(message, question, text, origin)
        if not text.strip():
            return
        if await answer_question(self.server, question["id"], text, origin):
            self._delete_user_message(message)
            self.reconcile_questions(question_id=question["id"])
        else:
            self._reply_to(message, self.closed_text(question["id"]))

    def _delete_user_message(self, message: dict) -> None:
        """Enqueue best-effort deletion of a user's accepted Telegram reply."""
        chat = message.get("chat")
        mid = message.get("message_id")
        if not (isinstance(chat, dict) and "id" in chat and isinstance(mid, int)):
            return
        self.enqueue(
            "deleteMessage",
            {"chat_id": chat["id"], "message_id": mid},
            cleanup={"message_id": mid, "fallback": None, "user_message": True},
        )

    def _reply_to(self, message, text, card=None, **params):
        """Send a reply in the originating thread."""
        self._send(
            message["chat"]["id"],
            text,
            message.get("message_thread_id"),
            card,
            reply_parameters={"message_id": message["message_id"]},
            **params,
        )

    def _forget_answers(self, alert_id):
        if alert_id in self.state["ask_tool_answers"]:
            del self.state["ask_tool_answers"][alert_id]
            self.save()

    def _alert(self, alert_id):
        return self.server.log.board["user_alerts"].get(alert_id) if alert_id else None

    def _answered(self, card, original):
        """Check both the original message and partial answers from other copies."""
        collected = self.state["ask_tool_answers"].get(card.get("alert_id"), {})
        return original.get("cleaned") or card["question"] in collected

    async def _answer_driver(self, message, card, answer, origin, callback=None):
        """Submit a button or typed answer and report failures on the same channel."""
        from flotilla import control

        def reject(text, *, closed=False):
            """Remove buttons only for a closed prompt."""
            if callback is not None:
                return self._ack(callback, text or None, clear=closed)
            self._reply_to(message, text)

        tool = card["kind"] == "ask_tool"
        if tool and callback is None:
            answer = answer.strip()
            if not answer:
                return
        alert_id = card.get("alert_id")
        alert = self._alert(alert_id)
        if (alert is None and (tool or callback is not None)) or (
            alert is not None and alert.get("resolved_ts") is not None
        ):
            return reject(self.permission_closed_text(alert_id), closed=True)

        session_id = card.get("session_id")
        name = self.server.log.name_of(session_id) if session_id else None
        if tool:
            original = self.state["questions"].get(str(origin["message_id"]))
            if self._answered(card, original or {}):
                return reject("Already answered", closed=True)
            answers = dict(self.state["ask_tool_answers"].get(alert_id, {}))
            answers[card["question"]] = answer
            index = _next_question(card, answers)
            if index is not None:
                self.state["ask_tool_answers"][alert_id] = answers
                self.save()
                if callback is not None:
                    self._ack(callback)
                else:
                    self._delete_user_message(message)
                self.reconcile_questions(alert_id=alert_id)
                thread = message.get("message_thread_id")
                return self.send_ask_tool_question(
                    origin["chat_id"],
                    name,
                    card,
                    index,
                    thread=thread if thread is not None else "Questions",
                )
        else:
            if callback is not None:
                answer = answer["label"] if isinstance(answer, dict) else str(answer)
            elif card.get("multi"):
                link = commands.board_link(self.server.config, name)
                return reject(f"Answer this multi-question prompt on the board: {link}")
            else:
                opts = _card_options(card)
                if opts and (
                    card["kind"] == "permission" or not card.get("allow_other")
                ):
                    resolved = resolve_permission_choice(opts, answer)
                    if resolved is None:
                        valid = ", ".join(label for label, _, _ in opts)
                        return reject(f"Invalid choice. Valid options: {valid}")
                    answer = resolved[1]
                elif not answer.strip():
                    return
            answers = {card["question"]: answer}
        if name is None:
            return reject(self.permission_closed_text(alert_id), closed=True)
        try:
            await control.answer_question(
                self.server, name, card["id"], answers, telegram_message=origin
            )
        except control.Unknown:
            if tool:
                self._forget_answers(alert_id)
            return reject(self.permission_closed_text(alert_id), closed=True)
        except control.Refused as error:
            text = str(error)
            closed = tool and text.startswith("Already ")
            if callback is None and not closed:
                if tool and not text:
                    return
                text = f"Could not answer: {text}"
            return reject(text, closed=closed)
        if tool:
            self._forget_answers(alert_id)
        if callback is not None:
            self._ack(callback)
        else:
            self._delete_user_message(message)
        if alert_id:
            self.reconcile_questions(alert_id=alert_id)

    async def command(
        self, chat_id: int, command: str, args: list[str], thread: int | None = None
    ) -> None:
        if command == "/mute":
            mute = args[0] if len(args) == 1 else None
            if mute not in MUTES:
                answer = "Use /mute 1h, /mute tomorrow or /mute off."
            else:
                until = mute_until(mute, datetime.now(UTC))
                self.mute(until)
                answer = (
                    f"Muted until {datetime.fromisoformat(until).astimezone():%Y-%m-%d %H:%M}."
                    if until
                    else "Unmuted."
                )
            return self._send(chat_id, answer, thread)
        if command == "/questions":
            return self.send_questions(chat_id, thread)
        text = await commands._render(self.server, command, args)
        self._send(chat_id, text, thread, parse_mode="HTML")

    def send_questions(self, chat_id: int, thread: int | None = None) -> None:
        asked = commands.open_questions(self.server)
        ask_tools = commands.open_ask_tool_questions(self.server)
        permissions = commands.open_permissions(self.server)
        if not asked and not ask_tools and not permissions:
            return self._send(chat_id, "No open questions.", thread)
        for question in asked:
            self.send_question(chat_id, question["session"], question, thread)
        for name, prompt in ask_tools:
            collected = self.state["ask_tool_answers"].get(prompt["alert_id"], {})
            index = _next_question(prompt, collected) or 0
            self.send_ask_tool_question(chat_id, name, prompt, index, thread=thread)
        for name, prompt in permissions:
            self.send_permission_question(chat_id, name, prompt, thread)

    async def press(self, callback: dict) -> None:
        message = callback["message"]
        data = callback.get("data") or ""
        prefix, separator, _ = data.partition(":")
        if separator and (action := self._callbacks.get(prefix + ":")):
            return await action(self, callback, data)
        card = self.state["questions"].get(str(message["message_id"]))
        if card is None:
            return self._ack(callback, "Unknown question", clear=True)
        kind = card.get("kind")
        if (
            data == OTHER
            and kind != "permission"
            and (kind != "question" or card.get("allow_other"))
        ):
            return self.ask_other(callback, card)
        driver = kind in _DRIVER_CARDS
        if not driver and data == DISMISS:
            return await self.dismiss_question(callback, card)
        options = card.get("options") or []
        if (
            (driver and not data.isascii())
            or not data.isdigit()
            or int(data) >= len(options)
        ):
            return self._ack(callback, "Unknown question")
        option = options[int(data)]
        if driver:
            return await self._answer_driver(
                message, card, option, _origin(message), callback
            )
        ok = await answer_question(self.server, card["id"], option, _origin(message))
        self._ack(callback, None if ok else self.closed_text(card["id"]), clear=not ok)
        if ok:
            self.reconcile_questions(question_id=card["id"])

    async def _send_ack_now(self, params: dict) -> None:
        try:
            await self.call("answerCallbackQuery", params)
        except TelegramError as error:
            self.failed("ack", error)
        else:
            self.recovered("ack")

    def _ack(self, callback, text=None, *, clear=False):
        params = {"callback_query_id": callback["id"]}
        if text is not None:
            params["text"] = text
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.enqueue("answerCallbackQuery", params)
        else:
            task = asyncio.create_task(self._send_ack_now(params))
            self._ack_tasks.add(task)
            task.add_done_callback(self._ack_tasks.discard)
        if not clear:
            return
        message = callback["message"]
        chat = message.get("chat")
        if (
            isinstance(chat, dict)
            and "id" in chat
            and isinstance(message.get("message_id"), int)
        ):
            params = {**_origin(message), "reply_markup": EMPTY_MARKUP}
            self.enqueue("editMessageReplyMarkup", params)

    def _manager_card(self, request_id: str) -> dict | None:
        entry = self.state["manager_cards"].get(request_id)
        if isinstance(entry, int):
            return {"message_id": entry}
        if isinstance(entry, dict) and isinstance(entry.get("message_id"), int):
            return entry
        return None

    async def press_manager_approval(self, callback: dict, data: str) -> None:
        from flotilla import control
        from flotilla.coordination import manager_actions

        payload = data.partition(":")[2]
        choice, _, request_id = payload.partition(":")
        decision = {"a": "allow", "d": "deny"}.get(choice)
        cards = self.state["manager_cards"]
        card = self._manager_card(request_id)
        expired = "This approval has expired."
        decided = "This request has already been decided."
        if (
            decision is None
            or not card
            or card["message_id"] != callback["message"]["message_id"]
        ):
            return self._ack(callback, expired, clear=True)
        row = self.server.log.board.get("manager_actions", {}).get(request_id)
        if row is not None and row["status"] != "pending_approval":
            return self._ack(callback, decided, clear=True)
        try:
            result = await manager_actions.decide(self.server, request_id, decision)
        except control.Unknown:
            return self._ack(callback, expired, clear=True)
        except control.Refused:
            return self._ack(callback, decided, clear=True)
        card["decided_on_telegram"] = True
        # A relink during decide replaces the account's card mapping.
        cards[request_id] = card
        self.save()
        self._ack(callback, f"Request {result['status'].replace('_', ' ')}.")
        self.reconcile_questions(manager_request_id=request_id)

    async def _press_continue(self, callback, data):
        self.allow_continue(callback, data.removeprefix(CONTINUE_PREFIX))

    def allow_continue(self, callback: dict, alert_id: str) -> None:
        from flotilla.control import Refused
        from flotilla.lifecycle.auto_continue import allow_auto_continue, effective

        text = "This usage-limit notice has expired"
        if target := self._continue_plan(alert_id):
            name, error_ts, session, _plan = target
            if effective(self.server.log.board, session)[0]:
                text = "Automatic continue is already on"
            else:
                try:
                    allow_auto_continue(self.server, name, error_ts)
                except Refused:
                    pass
                else:
                    text = "Automatic continue is on"
        self._ack(callback, text, clear=True)

    _callbacks: ClassVar = {
        MANAGER_DECISION_PREFIX: press_manager_approval,
        MANAGER_CONTROL_DECISION_PREFIX: press_manager_approval,
        CONTINUE_PREFIX: _press_continue,
    }

    def _continue_plan(self, alert_id):
        """Validate a usage-limit notice against the session's current error."""
        from flotilla.lifecycle.auto_continue import matching_error_plan

        board = self.server.log.board
        alert = board["user_alerts"].get(alert_id)
        if (
            alert is None
            or alert["kind"] != "session_error"
            or alert.get("resolved_ts")
        ):
            return None
        error_ts = alert["data"].get("error_ts")
        name = self.server.log.name_of(alert["session"])
        session = board["sessions"].get(name) if name is not None else None
        if session is None or error_ts is None:
            return None
        plan = matching_error_plan(self.server, name, session, error_ts)
        if plan is not None:
            return name, error_ts, session, plan
        return None

    async def dismiss_question(self, callback: dict, question: dict) -> None:
        from flotilla import control
        from flotilla.coordination import questions

        origin = _origin(callback["message"])
        try:
            async with self.server.lock:
                questions.dismiss(self.server, question["id"], telegram_message=origin)
        except (control.Unknown, control.Refused) as error:
            return self._ack(callback, str(error), clear=True)
        self._ack(callback)
        self.reconcile_questions(question_id=question["id"])

    def ask_other(self, callback: dict, question: dict) -> None:
        from flotilla.coordination.questions import closed_reason

        message = callback["message"]
        if question.get("kind") in _DRIVER_CARDS:
            alert_id = question.get("alert_id")
            alert = self._alert(alert_id)
            session_id = question.get("session_id")
            if (
                alert is None
                or alert.get("resolved_ts") is not None
                or not session_id
                or self.server.log.name_of(session_id) is None
            ):
                return self._ack(
                    callback, self.permission_closed_text(alert_id), clear=True
                )
            if question.get("kind") == "ask_tool" and self._answered(
                question, question
            ):
                return self._ack(callback, "Already answered", clear=True)
            prompt_text = str(question.get("question") or alert.get("text") or "")
        else:
            asked = self.server.log.board["questions"].get(question["id"])
            if (
                asked is None
                or closed_reason(asked) is not None
                or self.server.log.name_of(asked["session"]) is None
            ):
                return self._ack(callback, self.closed_text(question["id"]), clear=True)
            prompt_text = asked["question"]
        if message.get("date") == 0 and "message_thread_id" not in message:
            return self._ack(
                callback, "Card inaccessible. Use /questions to get a new copy."
            )
        self._ack(callback)
        first_line = (normalized(prompt_text).splitlines() or [""])[0]
        if len(first_line) > PROMPT_CHARS:
            first_line = first_line[: PROMPT_CHARS - 1] + "…"
        self._reply_to(
            message,
            f"Your answer to: {first_line}",
            {**question, "message_id": message["message_id"]},
            reply_markup={
                "force_reply": True,
                "input_field_placeholder": "Your answer",
            },
        )

    def closed_text(self, question_id: str) -> str:
        asked = self.server.log.board["questions"].get(question_id)
        if asked is not None and asked.get("dismissed_ts") is not None:
            return "Already dismissed"
        return "Already answered"

    def permission_closed_text(self, alert_id: str | None) -> str:
        alert = self._alert(alert_id)
        resolution = alert.get("resolution") if alert else None
        if isinstance(resolution, dict) and resolution.get("reason") == "cancelled":
            return "Already cancelled"
        return "Already answered"

    def reconcile_questions(
        self,
        question_id: str | None = None,
        *,
        alert_id: str | None = None,
        manager_request_id: str | None = None,
        secret_request_id: str | None = None,
    ) -> None:
        linked = self.state["linked"]
        if linked is None:
            return
        any_filter = any(
            value is not None
            for value in (question_id, alert_id, manager_request_id, secret_request_id)
        )
        partial = self.state["ask_tool_answers"]
        board = self.server.log.board
        if not any_filter or alert_id is not None:
            before = len(partial)
            for aid in list(partial) if alert_id is None else [alert_id]:
                alert = board["user_alerts"].get(aid)
                if alert is None or alert.get("resolved_ts") is not None:
                    partial.pop(aid, None)
            if len(partial) != before:
                self.save()
        queued = {
            item["cleanup"]["message_id"]
            for item in self.queue
            if item["cleanup"] is not None
        }

        def delete(mid, fallback, *, manager_id=None, secret_id=None):
            """Enqueue tidy deletion with an optional closed-state edit fallback."""
            cleanup = {"message_id": mid, "fallback": fallback}
            if manager_id is not None:
                cleanup["manager_request_id"] = manager_id
            if secret_id is not None:
                cleanup["secret_request_id"] = secret_id
            self.enqueue(
                "deleteMessage",
                {"chat_id": linked["chat_id"], "message_id": mid},
                cleanup=cleanup,
            )
            queued.add(mid)

        if not any_filter or question_id is not None or alert_id is not None:
            for key, card in self.state["questions"].items():
                mid = int(key)
                if card.get("cleaned") or mid in queued:
                    continue
                driver = card.get("kind") in _DRIVER_CARDS
                if driver:
                    if any_filter and (
                        alert_id is None or alert_id != card.get("alert_id")
                    ):
                        continue
                    outcome = self._driver_outcome(card)
                else:
                    if any_filter and (
                        question_id is None or question_id != card["id"]
                    ):
                        continue
                    outcome = self._question_outcome(card)
                if outcome is not None:
                    fallback = (
                        None
                        if "message_id" in card
                        else {"text": card["text"], "outcome": outcome}
                    )
                    delete(mid, fallback)

        if not any_filter or manager_request_id is not None or alert_id is not None:
            for req_id in list(self.state["manager_cards"]):
                if manager_request_id is not None and req_id != manager_request_id:
                    continue
                request = board.get("manager_actions", {}).get(req_id)
                if request is None or request["status"] == "pending_approval":
                    continue
                if (
                    any_filter
                    and manager_request_id is None
                    and request.get("alert_id") != alert_id
                ):
                    continue
                card = self._manager_card(req_id)
                if not card or card["message_id"] in queued or card.get("cleaned"):
                    continue
                denied = (
                    request.get("decision") == "deny" or request["status"] == "denied"
                )
                verb = "Denied" if denied else "Allowed"
                outcome = (
                    verb if card.get("decided_on_telegram") else f"{verb} on board"
                )
                fallback = (
                    {"text": card["text"], "outcome": outcome}
                    if isinstance(card.get("text"), str)
                    else {"markup_only": True}
                )
                delete(card["message_id"], fallback, manager_id=req_id)

        if not any_filter or secret_request_id is not None or alert_id is not None:
            for req_id, card in list(self.state["secret_cards"].items()):
                if not isinstance(card, dict) or not isinstance(
                    card.get("message_id"), int
                ):
                    continue
                if secret_request_id is not None and req_id != secret_request_id:
                    continue
                if (
                    any_filter
                    and secret_request_id is None
                    and card.get("alert_id") != alert_id
                ):
                    continue
                mid = card["message_id"]
                if mid in queued or card.get("cleaned"):
                    continue
                outcome = self._secret_outcome(req_id, card)
                if outcome is None:
                    continue
                fallback = (
                    {"text": card["text"], "outcome": outcome}
                    if isinstance(card.get("text"), str)
                    else None
                )
                delete(mid, fallback, secret_id=req_id)

    def _question_outcome(self, card):
        from flotilla.coordination.questions import closed_reason

        question = self.server.log.board["questions"].get(card["id"])
        if question is None or closed_reason(question) is None:
            return None
        answer = question["answer"]
        via_telegram = question.get("telegram_message") is not None
        if answer is None:
            if question.get("dismissed_by") == "session":
                reason = question.get("dismiss_reason")
                return (
                    f"Dismissed by session: {reason[:TEXT_CHARS]}"
                    if reason
                    else "Dismissed by session"
                )
            return "Dismissed" if via_telegram else "Dismissed on board"
        if isinstance(answer, list):
            answer = ", ".join(answer)
        if question.get("answered_via") == "manager":
            actor = self._actor(question, "answered_by")
            prefix = f"Answered by {actor}" if actor else "Answered on board"
        else:
            prefix = "Answered" if via_telegram else "Answered on board"
        return f"{prefix}: {str(answer)[:TEXT_CHARS]}"

    def _secret_outcome(self, req_id: str, card: dict) -> str | None:
        board = self.server.log.board
        request = board.get("secret_requests", {}).get(req_id)
        if request is not None:
            state = request.get("state")
            if state in ("provided", "revoked"):
                return "Provided on board"
            if state == "declined":
                return "Declined on board"
        alert = self._alert(card.get("alert_id"))
        if alert is not None and alert.get("resolved_ts") is not None:
            return "Cancelled"
        return None

    def _actor(self, data, field):
        actor = data.get(field)
        name = data.get(field + "_name")
        return (
            (self.server.log.name_of(actor) or name or actor)
            if isinstance(actor, str) and actor
            else name
        )

    def _driver_outcome(self, card):
        alert_id = card.get("alert_id")
        alert = self.server.log.board["user_alerts"].get(alert_id)
        if alert is None or alert.get("resolved_ts") is None:
            if card.get("kind") == "ask_tool":
                collected = self.state["ask_tool_answers"].get(alert_id, {})
                if card["question"] in collected:
                    return f"Answered: {str(collected[card['question']])[:TEXT_CHARS]}"
            return None
        resolution = alert.get("resolution") or {}
        reason = resolution.get("reason")
        if reason != "answered":
            return (
                "Answered on board"
                if card.get("kind") == "ask_tool" and reason is None
                else "Cancelled"
            )
        actor = self._actor(resolution, "answered_by")
        prefix = (
            "Answered"
            if resolution.get("telegram_message") is not None
            else "Answered on board"
        )
        if resolution.get("answered_via") == "manager" and actor:
            decision = resolution.get("decision_kind")
            if decision in ("allow", "allow_once", "allow_always"):
                return f"Allowed by {actor}"
            if decision in ("reject", "reject_once", "reject_always"):
                return f"Denied by {actor}"
            prefix = f"Answered by {actor}"
        answer = resolution.get("answer")
        return f"{prefix}: {str(answer)[:TEXT_CHARS]}" if answer else prefix

    def _send(self, chat_id, text, thread, card=None, **params):
        """Queue a text message with optional card state and Telegram formatting."""
        payload = {"chat_id": chat_id, "text": text, **params}
        self.enqueue("sendMessage", payload, card, thread=thread)

    def enqueue(
        self,
        method: str,
        params: dict,
        question: dict | None = None,
        *,
        cleanup: dict | None = None,
        thread: int | str | None = None,
    ) -> None:
        if isinstance(thread, int):
            params["message_thread_id"] = thread
        topic = thread if isinstance(thread, str) else None
        item = {
            "topic": topic,
            "method": method,
            "params": params,
            "question": question,
            "cleanup": cleanup,
        }
        self.queue.append(item)
        self.wake.set()

    def _mark_cleaned(self, cleanup: dict) -> None:
        """Persist cleaned=True for a tracked card once deletion or fallback edit finishes."""
        if cleanup.get("user_message"):
            return
        if manager_id := cleanup.get("manager_request_id"):
            card = self._manager_card(manager_id)
            if card:
                card["cleaned"] = True
                self.state["manager_cards"][manager_id] = card
                self.save()
            return
        if secret_id := cleanup.get("secret_request_id"):
            card = self.state["secret_cards"].get(secret_id)
            if isinstance(card, dict):
                card["cleaned"] = True
                self.save()
            return
        card = self.state["questions"].get(str(cleanup["message_id"]))
        if isinstance(card, dict):
            card["cleaned"] = True
            self.save()

    def _fallback_cleanup(self, item: dict, *, permanent: bool) -> None:
        """Enqueue a closed-state edit after a failed delete, or finish if none applies."""
        cleanup = item["cleanup"]
        if cleanup is None:
            return
        fallback = cleanup.get("fallback")
        if fallback is None:
            if permanent:
                self._mark_cleaned(cleanup)
            return
        target = {
            "chat_id": item["params"]["chat_id"],
            "message_id": cleanup["message_id"],
        }
        edit_cleanup = {
            key: value
            for key, value in cleanup.items()
            if key not in ("fallback", "user_message")
        }
        if fallback.get("markup_only"):
            self.enqueue(
                "editMessageReplyMarkup",
                {**target, "reply_markup": EMPTY_MARKUP},
                cleanup=edit_cleanup,
            )
        else:
            self.enqueue(
                "editMessageText",
                {
                    **target,
                    "reply_markup": EMPTY_MARKUP,
                    "text": _edit_text_with_outcome(
                        fallback["text"], fallback["outcome"]
                    ),
                },
                cleanup=edit_cleanup,
            )

    def _has_item(self, target: dict) -> bool:
        return any(item is target for item in self.queue)

    def _remove_item(self, target: dict) -> bool:
        for index, item in enumerate(self.queue):
            if item is target:
                del self.queue[index]
                return True
        return False

    def _next_queue_item(self) -> dict:
        for item in self.queue:
            if item["method"] in _FAST_METHODS:
                return item
        return self.queue[0]

    def _finish_send(self, item, result=None):
        """Retire a sent or permanently rejected message and reconcile saved cards."""
        self._remove_item(item)
        if cleanup := item["cleanup"]:
            self._mark_cleaned(cleanup)
        card = item["question"]
        if card is None or result is None:
            return
        mid = result["message_id"]
        if card.get("kind") in MANAGER_APPROVALS:
            self.state["manager_cards"][card["id"]] = {
                "message_id": mid,
                "text": item["params"]["text"],
            }
            self.save()
            return self.reconcile_questions(manager_request_id=card["id"])
        if card.get("kind") == "secret_request":
            cards = self.state["secret_cards"]
            cards[card["id"]] = {
                "message_id": mid,
                "alert_id": card.get("alert_id"),
                "text": item["params"]["text"],
            }
            for old in list(cards)[:-QUESTIONS_KEPT]:
                del cards[old]
            self.save()
            return self.reconcile_questions(secret_request_id=card["id"])
        self.remember(mid, card)
        if card.get("kind") in _DRIVER_CARDS:
            self.reconcile_questions(alert_id=card.get("alert_id"))
        else:
            self.reconcile_questions(question_id=card["id"])

    def _obsolete(self, card):
        from flotilla.coordination.questions import closed_reason

        board = self.server.log.board
        if card.get("kind") in MANAGER_APPROVALS:
            request = board.get("manager_actions", {}).get(card["id"])
            pending = request is not None and request["status"] == "pending_approval"
            return (
                not pending
                or not self.state["kinds"]["question"]
                or self.muted_until() is not None
            )
        if card.get("kind") == "secret_request":
            request = board.get("secret_requests", {}).get(card["id"])
            alert = board["user_alerts"].get(card.get("alert_id"))
            pending = request is not None and request["state"] == "pending"
            resolved = alert is not None and alert.get("resolved_ts") is not None
            return (
                not pending
                or resolved
                or not self.state["kinds"]["secret_request"]
                or self.muted_until() is not None
            )
        if card.get("kind") in _DRIVER_CARDS:
            alert_id = card.get("alert_id")
            alert = board["user_alerts"].get(alert_id)
            if alert is not None and alert.get("resolved_ts") is not None:
                return True
            if card.get("kind") == "ask_tool":
                collected = self.state["ask_tool_answers"].get(alert_id, {})
                return card.get("question") in collected
            return False
        question = board["questions"].get(card["id"])
        return question is not None and closed_reason(question) is not None

    async def _dispatch(self, item, topic, creating):
        topics = self.state["topics"]
        if creating:
            result = await self.call(
                "createForumTopic", {"chat_id": self.forum_id, "name": topic}
            )
            topics[topic] = result["message_thread_id"]
            self.save()
            return
        params = item["params"]
        if topic is not None:
            params = {**params, "message_thread_id": topics[topic]}
        return await self.call(item["method"], params)

    async def send_queue(self) -> None:
        backoff = BACKOFF_FIRST_SECONDS
        while True:
            if not self.queue:
                self.wake.clear()
                await self.wake.wait()
                continue
            item = self._next_queue_item()
            card = item["question"]
            if card is not None and self._obsolete(card):
                self._remove_item(item)
                continue
            topic = item["topic"]
            topics = self.state["topics"]
            creating = topic is not None and topic not in topics
            is_send = item["method"] == "sendMessage" and not creating
            if is_send and self._last_send_at is not None and SEND_SECONDS > 0:
                wait = SEND_SECONDS - (time.monotonic() - self._last_send_at)
                if wait > 0:
                    self.wake.clear()
                    try:
                        await asyncio.wait_for(self.wake.wait(), wait)
                    except TimeoutError:
                        pass
                    continue
            try:
                result = await self._dispatch(item, topic, creating)
            except TelegramError as error:
                self.failed("send", error)
                if not self._has_item(item):
                    continue
                detail = str(error).lower().replace("_", " ")
                if item["method"] == "deleteMessage":
                    if error.code in (400, 403):
                        backoff = BACKOFF_FIRST_SECONDS
                        gone = error.code == 400 and any(
                            reason in detail
                            for reason in (
                                "message to delete not found",
                                "message id invalid",
                            )
                        )
                        if gone:
                            self._finish_send(item)
                        else:
                            self._remove_item(item)
                            self._fallback_cleanup(item, permanent=True)
                    elif item.get("retries", 0) < DELETE_RETRIES:
                        item["retries"] = item.get("retries", 0) + 1
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, BACKOFF_MAX_SECONDS)
                        continue
                    else:
                        backoff = BACKOFF_FIRST_SECONDS
                        self._remove_item(item)
                        self._fallback_cleanup(item, permanent=False)
                elif error.code != 400:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, BACKOFF_MAX_SECONDS)
                    continue
                else:
                    missing = ("thread not found", "topic not found", "topic deleted")
                    if (
                        topic is not None
                        and not creating
                        and not item.get("recreated")
                        and any(reason in detail for reason in missing)
                    ):
                        del topics[topic]
                        self.save()
                        item["recreated"] = True
                    else:
                        backoff = BACKOFF_FIRST_SECONDS
                        self._finish_send(item)
            else:
                backoff = BACKOFF_FIRST_SECONDS
                if not creating:
                    self.recovered("send")
                    if is_send:
                        self._last_send_at = time.monotonic()
                    if self._has_item(item):
                        self._finish_send(item, result)

    def remember(self, message_id: int, question: dict) -> None:
        questions = self.state["questions"]
        questions[str(message_id)] = question
        for old in list(questions)[:-QUESTIONS_KEPT]:
            del questions[old]
        self.save()

    async def watch_log(self) -> None:
        self.server.log.add_listener(self._log_wake.set)
        try:
            self.reconcile_questions()
            board = self.server.log.board
            for request in board.get("manager_actions", {}).values():
                if request["status"] == "pending_approval":
                    self.notify_safely(
                        {
                            "type": "user_alert",
                            **board["user_alerts"][request["alert_id"]],
                        }
                    )
            pressure = {}
            while True:
                self._log_wake.clear()
                events = self.server.log.events
                new, self.cursor = events[self.cursor :], len(events)
                for event in new:
                    spec = (
                        ALERT_SPECS.get(event["kind"])
                        if event["type"] == "user_alert"
                        else None
                    )
                    if spec and spec.await_attribution:
                        pressure[event["id"]] = (
                            event,
                            time.monotonic() + RESOURCE_ATTRIBUTION_SECONDS,
                        )
                    else:
                        self.notify_safely(event)
                for alert_id, (event, deadline) in list(pressure.items()):
                    if (
                        time.monotonic() < deadline
                        and self.server.resources.awaiting_attribution(alert_id)
                    ):
                        continue
                    del pressure[alert_id]
                    self.notify_safely(event)
                if len(self.server.log.events) > self.cursor:
                    continue
                timeout = WATCH_SECONDS
                if pressure:
                    next_due = min(deadline for _, deadline in pressure.values())
                    timeout = min(timeout, max(0.01, next_due - time.monotonic()))
                try:
                    await asyncio.wait_for(self._log_wake.wait(), timeout)
                except TimeoutError:
                    pass
        finally:
            self.server.log.remove_listener(self._log_wake.set)

    def notify_safely(self, event: dict) -> None:
        try:
            self.notify(event)
        except Exception as error:
            if self.errors.get("alert") != repr(error):
                logger.exception("telegram alert failed; alerts go on")
            self.errors["alert"] = repr(error)

    def send_manager_approval(self, chat_id: int, alert: dict) -> None:
        data = alert["data"]
        request_id = data["request_id"]
        request = self.server.log.board["manager_actions"].get(request_id)
        if (
            request is None
            or request["status"] != "pending_approval"
            or request_id in self.state["manager_cards"]
        ):
            return
        cards = (item["question"] for item in self.queue)
        if any(
            card and card.get("kind") in MANAGER_APPROVALS and card["id"] == request_id
            for card in cards
        ):
            return
        kind = request["kind"]
        spec = ALERT_SPECS[kind]
        prefix = (
            MANAGER_CONTROL_DECISION_PREFIX if spec.control else MANAGER_DECISION_PREFIX
        )
        lines, fields = spec.approval(request["manager_name"], data)
        for label, value in fields.items():
            if value is not None:
                limit = TEXT_CHARS if label == "Summary" else 300
                preview = value if len(value) <= limit else value[: limit - 1] + "…"
                lines.append(f"{label}: {preview}")
        lines.append(
            commands.board_link(
                self.server.config, self.server.log.name_of(request["manager"])
            )
        )
        row = [
            _button("Allow", f"{prefix}a:{request_id}"),
            _button("Deny", f"{prefix}d:{request_id}"),
        ]
        self._send(
            chat_id,
            "\n".join(lines),
            spec.telegram_topic,
            {"id": request_id, "kind": kind},
            reply_markup={"inline_keyboard": [row]},
        )

    def _secret_card(self, chat_id, name, event, topic) -> bool:
        label = str(event["data"].get("label") or event["text"])
        head = _heading("secret", name)
        who = f"Session {name}" if name else "A session"
        body = f"{head}{who} requested secret {label} — enter it on the board\n{commands.board_link(self.server.config, name)}"
        req_id = event["data"].get("secret_request_id")
        card = (
            {"id": req_id, "kind": "secret_request", "alert_id": event.get("id")}
            if isinstance(req_id, str) and req_id
            else None
        )
        self._send(chat_id, body, topic, card)
        return True

    def _question_card(self, chat_id, name, event, topic) -> bool:
        data = event["data"]
        if question := ask_user_question(event):
            self.send_question(chat_id, name, question, topic)
        elif prompt := driver_question(event):
            self.send_permission_question(
                chat_id,
                name,
                prompt,
                "Approvals" if prompt["kind"] == "permission" else topic,
            )
        elif tool := ask_tool_question(self.server, event):
            self.send_ask_tool_question(chat_id, name, tool, 0, thread=topic)
        elif "tool_use_id" in data and data.get("questions"):
            self._send_readonly(chat_id, name, topic, data["questions"])
        else:
            return False
        return True

    def notify(self, event: dict) -> None:
        # Always clean up closed cards, even when notifications are muted.
        if event["type"] in ("session_forget", "runner_starting"):
            return self.reconcile_questions()
        if event["type"] in ("user_answer", "user_question_dismissed"):
            return self.reconcile_questions(question_id=event["id"])
        if event["type"] in ("manager_action_decided", "manager_action_finished"):
            return self.reconcile_questions(manager_request_id=event["id"])
        if event["type"] in ("secret_provided", "secret_declined"):
            return self.reconcile_questions(secret_request_id=event["id"])
        if event["type"] == "user_alert_resolved":
            self._forget_answers(event["id"])
            return self.reconcile_questions(alert_id=event["id"])
        linked, kinds = self.state["linked"], self.state["kinds"]
        if linked is None or self.muted_until() is not None:
            return
        chat_id = linked["chat_id"]
        params = {}
        if event["type"] == "user_alert":
            kind = event["kind"]
            spec = ALERT_SPECS[kind]
            if spec.approval:
                if kinds["question"]:
                    self.send_manager_approval(chat_id, event)
                return
            if not kinds[kind] or (
                spec.check_eligibility
                and not event["data"].get("telegram_eligible", True)
            ):
                return
            if spec.await_attribution:
                event = {
                    **event,
                    **self.server.log.board["user_alerts"].get(event["id"], {}),
                }
            name = (
                self.server.log.name_of(event["session"]) if event["session"] else None
            )
            topic = spec.telegram_topic
            if spec.send_card and spec.send_card(self, chat_id, name, event, topic):
                return
            tag = spec.telegram_tag(event["data"]) if spec.telegram_tag else kind
            head = _heading(tag, name)
            text = (
                spec.notice(self.server, event["data"], TEXT_CHARS)
                if spec.notice
                else event["text"][:TEXT_CHARS]
            )
            if spec.empty_topic and not event["data"]:
                topic = spec.empty_topic
            markup = self.continue_markup(event["id"])
            if markup is not None:
                params["reply_markup"] = markup
        elif (
            event["type"] == "message" and kinds["messages"] and between_sessions(event)
        ):
            kind = event["kind"]
            if kind == "ack" and not event["text"].strip():
                # A bare ack only closes a message; there is nothing to read.
                return
            topic = ALERT_SPECS["messages"].telegram_topic
            name = event["to"]
            label = " ".join(
                part
                for part in (kind, event["id"], event.get("re") and f"re {event['re']}")
                if part
            )
            head = _heading(label, f"{event['from']} → {event['to']}")
            text = event["text"][:TEXT_CHARS]
        else:
            return
        body = f"{head}{text}\n{commands.board_link(self.server.config, name)}"
        self._send(chat_id, body, topic, **params)

    def continue_markup(self, alert_id: str) -> dict | None:
        target = self._continue_plan(alert_id)
        if target and target[-1]["state"] == "off":
            button = _button("Allow automatic continue", CONTINUE_PREFIX + alert_id)
            return {"inline_keyboard": [[button]]}
        return None

    def send_permission_question(self, chat_id, name, prompt, thread=None):
        """Show driver prompts, routing multi-question answers to the board."""
        kind = prompt["kind"]
        card = _pick(prompt, "kind alert_id id session_id question")
        if kind == "question" and prompt.get("multi"):
            card.update(options=[], allow_other=False, multi=True)
            return self._send_readonly(
                chat_id, name, thread, prompt.get("questions") or [], card
            )
        head = _heading(kind, name)
        manager = self._actor(prompt, "escalated_from")
        reason = prompt.get("escalated_reason")
        if manager or reason:
            source = f" from {manager}" if manager else ""
            detail = f": {str(reason)[:200]}" if reason else ""
            head += f"Escalated{source}{detail}\n"
        card["options"] = prompt["options"]
        if kind == "question":
            card.update(allow_other=prompt["allow_other"], multi=False)
        self._send_options(chat_id, name, thread, head, card, card["options"])

    def _send_readonly(self, chat_id, name, thread, questions, card=None):
        """Show the full list for prompts that must be answered on the board."""
        link = commands.board_link(self.server.config, name)
        text = fit(_heading("question", name), ask_tool_text(questions), f"\n{link}")
        if card is not None:
            card["text"] = text
        self._send(chat_id, text, thread, card)

    def _send_options(self, chat_id, name, thread, head, card, options, question=None):
        """Show all options in text and attach buttons for the first page."""
        link = commands.board_link(self.server.config, name)
        if question is None:
            question = card["question"]
        params = {}
        if options:
            kind = card.get("kind")
            numbered = kind in (None, "ask_tool")
            other = numbered or card.get("allow_other")
            lines = _option_lines(options, descriptions=kind != "permission")
            buttons = [
                _button(str(index + 1) if numbered else option["label"], str(index))
                for index, option in enumerate(options[:BUTTONS])
            ]
            rows = [list(row) for row in batched(buttons, BUTTONS_PER_ROW)]
            if other:
                rows.append([_button("Other", OTHER)])
                if kind is None:
                    rows[-1].append(_button("Dismiss", DISMISS))
            params["reply_markup"] = {"inline_keyboard": rows}
            hint = REPLY_HINT if other else "Tap a button or reply to this message."
            text = fit(
                head, f"{question}\n\n" + "\n".join(lines), f"\n\n{link}\n\n{hint}"
            )
        else:
            text = fit(head, question, f"\n{link}\n\n{REPLY_HINT}")
        card["text"] = text
        self._send(chat_id, text, thread, card, **params)

    def send_ask_tool_question(self, chat_id, name, prompt, index=0, thread=None):
        """Send the current step of an SDK questionnaire."""
        questions = prompt["questions"]
        if not (0 <= index < len(questions)):
            return
        question = questions[index]
        q_text = str(question.get("question") or "")
        total = len(questions)
        tag = f"question {index + 1}/{total}" if total > 1 else "question"
        head = _heading(tag, name)
        raw_options = [
            opt
            for opt in (question.get("options") or [])
            if isinstance(opt, dict) and opt.get("label")
        ]
        shown = [str(opt["label"]) for opt in raw_options[:BUTTONS]]
        card = _pick(prompt, "alert_id id session_id questions")
        card.update(kind="ask_tool", index=index, question=q_text, options=shown)
        self._send_options(chat_id, name, thread, head, card, raw_options)

    def send_question(self, chat_id, name, question, thread=None):
        """Render a board question with numbered answer buttons."""
        options = list(question["options"] or [])
        card = {"id": question["id"], "options": options[:BUTTONS]}
        labels = [{"label": label} for label in options]
        head = _heading("question", name)
        self._send_options(
            chat_id, name, thread, head, card, labels, question["question"]
        )


def between_sessions(event: dict) -> bool:
    return event.get("via") == "flotilla" or (
        is_observed(event) and event["direction"] == "in" and event["kind"] == "session"
    )
