"""A fake Telegram Bot API for the flotilla-telegram tests, served by the test process on 127.0.0.1 and reached through
FLOTILLA_TELEGRAM_API. It records every call, serves queued updates to getUpdates, and can fail or delay sendMessage."""

from collections import defaultdict
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "123456789:TEST-fake-token-for-flotilla-tests"


CHAT = -1001234567890
ALICE = 42
TOPICS = {"Questions": 101, "Approvals": 202, "Alerts": 303, "Agent alerts": 505}
BOT = {"id": 123456789, "is_bot": True, "first_name": "Flotilla", "username": "flotilla_test_bot"}


def actor(uid):
    """Build the user who sent a message or pressed a button."""
    if uid == ALICE:
        return {"id": uid, "is_bot": False, "first_name": "Alice", "username": "alice"}
    return {"id": uid, "is_bot": False, "first_name": "Bob" if uid == 43 else f"user{uid}"}


def chat(cid):
    """Return a forum supergroup or private chat."""
    if cid < 0:
        return {"id": cid, "type": "supergroup", "is_forum": True, "title": f"Group {cid}"}
    return {"id": cid, "type": "private"}


class FakeTelegram:
    def __init__(self, token=TOKEN):
        self.token = token
        self.calls: list[dict] = []        # {"t", "method", "params"}
        self.updates: list[dict] = []
        self.delivered: list[tuple[dict, int]] = []  # (sendMessage params, message_id) of the sends that succeeded
        self.next_update_id = 1
        self.next_message_id = defaultdict(lambda: 1000)
        self.topic_script = defaultdict(list)
        self.send_errors = []
        self.fail_sends = 0                # the next n sendMessage calls answer HTTP 500
        self.delete_failures: set[int] = set()
        # Scripted deleteMessage outcomes per message ID: a list is consumed one call at a time, then delete_always
        # applies. An outcome is an HTTP status (200, 400, 403, 429, 500), a (status, description) tuple, or "drop"
        # for a connection closed with no answer.
        self.delete_script: dict[int, list] = {}
        self.delete_always: dict[int, object] = {}
        self.edit_failures: set[int] = set()
        self.hold_send: tuple[str, threading.Event] | None = None
        self.send_delay = 0.0              # seconds each sendMessage takes
        self.closing = False
        self.cond = threading.Condition()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.handle_call()

            def do_POST(self):
                self.handle_call()

            def handle_call(self):
                parsed = urllib.parse.urlparse(self.path)
                params = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                if body:
                    if "json" in (self.headers.get("Content-Type") or ""):
                        params.update(json.loads(body))
                    else:
                        params.update({k: v[-1] for k, v in urllib.parse.parse_qs(body.decode()).items()})
                prefix = f"/bot{fake.token}/"
                if not parsed.path.startswith(prefix):
                    return self.reply(404, {"ok": False, "error_code": 404, "description": "Not Found"})
                method = parsed.path[len(prefix):]
                status, result = fake.answer(method, params)
                if status == 0:  # "drop": close the connection without an answer, a network error for the client
                    self.close_connection = True
                    return
                self.reply(status, result)

            def reply(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def answer(self, method, params):
        with self.cond:
            self.calls.append({"t": time.monotonic(), "method": method, "params": params})
        if method == "getUpdates":
            offset = int(params.get("offset") or 0)
            wait = min(float(params.get("timeout") or 0), 0.15)
            with self.cond:
                self.cond.wait_for(lambda: self.closing or [u for u in self.updates if u["update_id"] >= offset], wait)
                got = [u for u in self.updates if u["update_id"] >= offset]
            return 200, {"ok": True, "result": got}
        if method == "createForumTopic":
            name = params["name"]
            with self.cond:
                script = self.topic_script[name]
                result = script.pop(0) if script else TOPICS.get(name, "Bad Request: unexpected topic")
            if isinstance(result, str):
                return 400, {"ok": False, "error_code": 400, "description": result}
            return 200, {"ok": True, "result": {"message_thread_id": result, "name": name, "icon_color": 7322096}}
        if method == "sendMessage":
            hold = self.hold_send
            if hold is not None and hold[0] in params.get("text", ""):
                if not hold[1].wait(20):
                    return 500, {"ok": False, "error_code": 500, "description": "Test send was not released"}
            if self.send_delay:
                with self.cond:
                    self.cond.wait_for(lambda: self.closing, self.send_delay)
            with self.cond:
                if self.fail_sends > 0:
                    self.fail_sends -= 1
                    return 500, {"ok": False, "error_code": 500, "description": "Internal Server Error"}
                if self.send_errors:
                    status, description = self.send_errors.pop(0)
                    return status, {"ok": False, "error_code": status, "description": description}
                cid = int(params["chat_id"])
                self.next_message_id[cid] += 1
                mid = self.next_message_id[cid]
                self.delivered.append((params, mid))
            return 200, {"ok": True, "result": self.bot_message(cid, mid)}
        if method == "deleteMessage":
            mid = int(params["message_id"])
            with self.cond:
                script = self.delete_script.get(mid)
                outcome = script.pop(0) if script else self.delete_always.get(mid)
            if outcome == "drop":
                return 0, None
            if outcome == 200:
                return 200, {"ok": True, "result": True}
            if isinstance(outcome, tuple):
                status, description = outcome
                return status, {"ok": False, "error_code": status, "description": description}
            if outcome == 403:
                return 403, {"ok": False, "error_code": 403, "description": "Forbidden: message can't be deleted"}
            if outcome == 429:
                return 429, {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 1",
                             "parameters": {"retry_after": 1}}
            if outcome is not None:
                return outcome, {"ok": False, "error_code": outcome, "description": f"Error {outcome}"}
        if method == "deleteMessage" and int(params["message_id"]) in self.delete_failures:
            return 400, {"ok": False, "error_code": 400, "description": "Bad Request: message can't be deleted"}
        if method == "editMessageText" and int(params["message_id"]) in self.edit_failures:
            return 500, {"ok": False, "error_code": 500, "description": "Internal Server Error"}
        if method in ("editMessageText", "answerCallbackQuery", "deleteWebhook", "setMyCommands"):
            return 200, {"ok": True, "result": True}
        if method == "getMe":
            return 200, {"ok": True, "result": {"id": 123456789, "is_bot": True, "username": "flotilla_test_bot"}}
        return 200, {"ok": True, "result": True}

    def push(self, update):
        with self.cond:
            update = {"update_id": self.next_update_id, **update}
            self.next_update_id += 1
            self.updates.append(update)
            self.cond.notify_all()
        return update

    def bot_message(self, cid, mid):
        """Look up a callback or reply target within its chat."""
        params = next((p for p, m in self.delivered if mid == m and int(p["chat_id"]) == cid), {})
        msg = {"message_id": mid, "chat": chat(cid), "from": BOT, "date": int(time.time()),
               "text": params.get("text", "")}
        if "message_thread_id" in params:
            msg.update(message_thread_id=int(params["message_thread_id"]), is_topic_message=True)
        return msg

    def message(self, chat_id, text, chat_type=None, reply_to=None, username=None, first_name=None, date=None,
                from_id=None, thread=None):
        """Queue a user message in the supplied thread or its reply target's thread."""
        sender = actor(from_id or (ALICE if chat_id < 0 else chat_id))
        if first_name:
            sender["first_name"] = first_name
        if username:
            sender["username"] = username
        with self.cond:
            self.next_message_id[chat_id] += 1
            msg = {"message_id": self.next_message_id[chat_id], "date": int(date or time.time()), "text": text,
                   "chat": chat(chat_id), "from": sender}
        if chat_type:
            msg["chat"] = {"id": chat_id, "type": chat_type}
        if reply_to is not None:
            msg["reply_to_message"] = self.bot_message(chat_id, reply_to)
            if thread is None:
                thread = msg["reply_to_message"].get("message_thread_id")
        if thread is not None:
            msg.update(message_thread_id=thread, is_topic_message=True)
        return self.push({"message": msg})

    def press(self, chat_id, message_id, data, from_id=None):
        """Queue a callback from a user on a bot-authored card."""
        return self.push({"callback_query": {
            "id": f"cb{self.next_update_id}", "data": data, "from": actor(from_id or (ALICE if chat_id < 0 else chat_id)),
            "message": self.bot_message(chat_id, message_id)}})

    def membership(self, chat_id, from_id, old="left", new="administrator", is_member=True):
        """Queue a bot membership change, distinguishing restricted members from nonmembers."""
        def member(status):
            """Supply the status-specific fields of a ChatMember."""
            entry = {"user": BOT, "status": status}
            if status == "administrator":
                entry.update(can_manage_topics=True, can_delete_messages=True)
            elif status == "restricted":
                entry.update(is_member=is_member, until_date=0)
            elif status == "kicked":
                entry.update(until_date=0)
            return entry

        return self.push({"my_chat_member": {
            "chat": chat(chat_id), "from": actor(from_id), "date": int(time.time()),
            "old_chat_member": member(old), "new_chat_member": member(new)}})

    def channel_post(self, chat_id, text):
        return self.push({"channel_post": {"message_id": 1000 + self.next_update_id, "date": int(time.time()),
                                           "text": text, "chat": {"id": chat_id, "type": "channel"}}})

    def of(self, method, chat_id=None):
        return [c for c in self.calls if c["method"] == method
                and (chat_id is None or str(c["params"].get("chat_id")) == str(chat_id))]

    def sent(self, chat_id=None):
        """The successful-or-not sendMessage calls, with params, in order."""
        return self.of("sendMessage", chat_id)

    def non_polling(self):
        return [c for c in self.calls if c["method"] != "getUpdates"]

    def close(self):
        with self.cond:
            self.closing = True
            self.cond.notify_all()
        self.server.shutdown()
        self.server.server_close()


def buttons(call):
    """The inline buttons of a sendMessage call: [(text, callback_data)]."""
    markup = call["params"].get("reply_markup") or {}
    if isinstance(markup, str):
        markup = json.loads(markup)
    return [(b.get("text"), b.get("callback_data")) for row in markup.get("inline_keyboard", []) for b in row]
