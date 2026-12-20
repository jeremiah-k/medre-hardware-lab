"""Minimal scriptable fake of the Telegram Bot API for the hardware lab.

Serves exactly the Bot API surface the medre Telegram adapter uses at its
lab-held head ``a22245417d54d1439c05cf2e7a182eadb60950c1`` (aiogram 3.34):

- ``getMe``            (session.py:88, startup verification)
- ``getWebhookInfo``   (session.py:89, webhook conflict detection)
- ``getUpdates``       (session.py:100/118 poll, cli.py:156 address lookup)
- ``sendMessage``      (session.py:359, delivery and degraded re-send)
- ``setMessageReaction`` (session.py:293, native reaction)
- ``sendChatAction``   (session.py:328, typing indicator)

Every Bot API request is recorded (method, form payload, order, response
status) into a queryable log. A control plane on the same port scripts the
next responses per method and injects faults: 400 with description, 403,
404, 429 with ``retry_after``, and a response timeout. Updates for
``getUpdates`` long-polling are queued through the same control plane.

Run standalone (container entry) or in-process for tests:

    python -m lab.fakes.telegram --port 18080

Control plane (JSON):

- ``POST /__control/reset``                clear log, scripts, queue, counters
- ``POST /__control/script``               ``{"method": "sendMessage",
                                            "responses": [...]}``
- ``POST /__control/updates``              ``{"update": {...}}`` (auto
                                           ``update_id``), ``{"updates": [...]}``,
                                           or ``{"build": {"kind": ..., ...}}``
- ``GET  /__control/log?method=&since=&limit=``  recorded requests in order
- ``GET  /__control/state``                counters, readiness probe

Response specs (each consumed once, FIFO per method):

- ``{"result": <any>}``                        canned ok result
- ``{"fault": "bad_request", "description": str}``  400 envelope
- ``{"fault": "forbidden", "description": str}`     403 envelope
- ``{"fault": "not_found", "description": str}`     404 envelope
- ``{"fault": "flood", "retry_after": int}`         429 envelope with
                                               ``parameters.retry_after``
- ``{"fault": "timeout", "seconds": float}`         hold the response, then
                                               serve the default/result

The fake never talks to the network; it proves what the adapter sends and
how it branches, never that the real Telegram service accepts it.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import HTTP as HTTP_POLICY
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18080
DEFAULT_TOKEN = "7309002009:LAB-fake-token-0000000000000000000"

# Fixed fixture constants; nothing in the fake depends on the wall clock.
BOT_ID = 7309002009
FIXED_DATE = 1766000000
FIRST_UPDATE_ID = 1000
FIRST_MESSAGE_ID = 100

BOT_USER = {
    "id": BOT_ID,
    "is_bot": True,
    "first_name": "LabFake",
    "username": "lab_fake_bot",
}

BOT_USER_FULL = {
    **BOT_USER,
    "can_join_groups": True,
    "can_read_all_group_messages": True,
    "supports_inline_queries": False,
    "can_connect_to_business": False,
    "has_main_web_app": False,
    "has_topics_enabled": False,
    "allows_users_to_create_topics": False,
    "has_topic_sidebar": False,
    "can_manage_bots": False,
    "supports_guest_queries": False,
    "needs_inline_query_location": False,
    "supports_join_request_queries": False,
}

KNOWN_METHODS = frozenset(
    {
        "getme",
        "getwebhookinfo",
        "getupdates",
        "sendmessage",
        "setmessagereaction",
        "sendchataction",
    }
)

FAULT_STATUS = {"bad_request": 400, "forbidden": 403, "not_found": 404, "flood": 429}
DEFAULT_DESCRIPTION = {
    "bad_request": "Bad Request",
    "forbidden": "Forbidden: bot was blocked by the user",
    "not_found": "Not Found",
    "flood": "Too Many Requests: retry after the requested delay",
}


@dataclass
class RequestRecord:
    """One recorded Bot API request in the order it arrived."""

    seq: int
    method: str
    payload: dict[str, str]
    status: int | None = None
    responded: bool = False
    at: float = field(default_factory=time.time)  # diagnostics only

    def copy(self) -> "RequestRecord":
        return RequestRecord(
            seq=self.seq,
            method=self.method,
            payload=dict(self.payload),
            status=self.status,
            responded=self.responded,
            at=self.at,
        )


def chat_type_for(chat_id: int) -> str:
    if chat_id > 0:
        return "private"
    if str(chat_id).startswith("-100"):
        return "supergroup"
    return "group"


class TelegramFake:
    """In-process fake Bot API server; same code serves the container image."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str = DEFAULT_TOKEN,
    ) -> None:
        self.host = host
        self.requested_port = port
        self.token = token
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stopped = threading.Event()
        self._log: list[RequestRecord] = []
        self._next_seq = 1
        self._scripts: dict[str, list[dict[str, Any]]] = {}
        self._updates: list[dict[str, Any]] = []
        self._next_update_id = FIRST_UPDATE_ID
        self._next_message_id = FIRST_MESSAGE_ID
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = port

    # ---- lifecycle -------------------------------------------------

    def start(self) -> "TelegramFake":
        if self._server is not None:
            raise RuntimeError("TelegramFake is already running")
        self._stopped.clear()
        server = ThreadingHTTPServer((self.host, self.requested_port), _Handler)
        server.fake = self  # type: ignore[attr-defined]
        server.daemon_threads = True
        self._server = server
        self.port = server.server_address[1]
        self._thread = threading.Thread(
            target=server.serve_forever,
            name="lab-fake-telegram",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is None:
            return
        self._stopped.set()
        with self._cond:
            self._cond.notify_all()
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None

    def __enter__(self) -> "TelegramFake":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    # ---- control API (in-process mirror of the HTTP control plane) --

    def reset(self) -> None:
        with self._cond:
            self._log.clear()
            self._next_seq = 1
            self._scripts.clear()
            self._updates.clear()
            self._next_update_id = FIRST_UPDATE_ID
            self._next_message_id = FIRST_MESSAGE_ID
            self._cond.notify_all()

    def script(self, method: str, responses: list[dict[str, Any]]) -> None:
        """Queue scripted responses (or ``[]`` to clear) for one method."""
        if not isinstance(responses, list):
            raise ValueError("responses must be a list")
        for spec in responses:
            fault = spec.get("fault")
            if (
                "result" not in spec
                and fault not in FAULT_STATUS
                and fault != "timeout"
            ):
                raise ValueError(f"unusable response spec: {spec!r}")
            if fault == "timeout" and float(spec.get("seconds", 0)) <= 0:
                raise ValueError("timeout fault needs positive seconds")
            if fault == "flood" and int(spec.get("retry_after", 0)) <= 0:
                raise ValueError("flood fault needs positive retry_after")
        with self._lock:
            if responses:
                self._scripts.setdefault(method.lower(), []).extend(responses)
            else:
                self._scripts.pop(method.lower(), None)

    def queue_update(self, update: dict[str, Any]) -> int:
        """Queue one raw update dict; auto-assign ``update_id`` when absent."""
        if not isinstance(update, dict):
            raise ValueError("update must be a JSON object")
        with self._cond:
            raw_id = update.get("update_id")
            update_id = int(raw_id) if raw_id is not None else self._next_update_id
            update["update_id"] = update_id
            if update_id >= self._next_update_id:
                self._next_update_id = update_id + 1
            self._updates.append(update)
            self._updates.sort(key=lambda item: item["update_id"])
            self._cond.notify_all()
        return update_id

    def build_update(
        self,
        kind: str = "message",
        *,
        chat_id: int = -1001234567890,
        chat_type: str = "supergroup",
        message_id: int = 77,
        text: str = "hello from the lab fake",
        sender_id: int = 13,
        sender_first_name: str = "Lab Sender",
        topic: int | None = None,
        date: int = FIXED_DATE,
        edit_date: int = FIXED_DATE + 60,
        emoji: str = "👍",
    ) -> dict[str, Any]:
        """Build one update shape the held-head adapter decodes and admits.

        ``message``/``edited_message`` carry the fields the session gate
        reads (chat type, nonempty text, non-bot sender, ``edit_date`` for
        edits); ``message_reaction`` pins ``is_forum: false`` because the
        adapter refuses supergroup reactions unless that is proven.
        """
        chat: dict[str, Any] = {"id": chat_id, "type": chat_type}
        sender = {"id": sender_id, "is_bot": False, "first_name": sender_first_name}
        message: dict[str, Any] = {
            "message_id": message_id,
            "chat": chat,
            "date": date,
            "from": sender,
        }
        if kind == "message_reaction":
            message["user"] = sender
            message["date"] = date
            message["new_reaction"] = [{"type": "emoji", "emoji": emoji}]
            message["old_reaction"] = []
            # Reaction admission denies supergroups unless is_forum is False.
            if chat_type == "supergroup":
                chat["is_forum"] = False
        else:
            message["text"] = text
            if kind == "edited_message":
                message["edit_date"] = edit_date
            if topic is not None:
                message["message_thread_id"] = topic
                message["is_topic_message"] = True
            if kind not in ("message", "edited_message", "message_reaction"):
                raise ValueError(f"unknown update kind: {kind!r}")
        return {"update_id": None, kind: message}

    def log(
        self,
        method: str | None = None,
        since: int = 0,
        limit: int | None = None,
    ) -> list[RequestRecord]:
        """Copies of recorded requests in arrival order, queryable."""
        with self._lock:
            entries = [
                entry.copy()
                for entry in self._log
                if entry.seq > since and (method is None or entry.method == method)
            ]
        return entries if limit is None else entries[: max(limit, 0)]

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "bot_id": BOT_ID,
                "log_size": len(self._log),
                "next_seq": self._next_seq,
                "queued_updates": len(self._updates),
                "next_update_id": self._next_update_id,
                "next_message_id": self._next_message_id,
                "scripted_methods": sorted(self._scripts),
                "running": self._server is not None,
            }

    # ---- wire handling ---------------------------------------------

    def _record(self, method: str, payload: dict[str, str]) -> RequestRecord:
        with self._lock:
            record = RequestRecord(seq=self._next_seq, method=method, payload=payload)
            self._next_seq += 1
            self._log.append(record)
        return record

    def _next_script(self, method: str) -> dict[str, Any] | None:
        with self._lock:
            queue = self._scripts.get(method)
            return queue.pop(0) if queue else None

    def _hold(self, seconds: float) -> None:
        """Interruptible hold; returns early when the fake stops."""
        self._stopped.wait(seconds)

    def _serve_bot_method(
        self, method: str, payload: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        spec = self._next_script(method)
        if spec is None:
            return 200, {"ok": True, "result": self._default_result(method, payload)}
        fault = spec.get("fault")
        if fault == "timeout":
            self._hold(float(spec.get("seconds", 30)))
            result = (
                spec["result"]
                if "result" in spec
                else self._default_result(method, payload)
            )
            return 200, {"ok": True, "result": result}
        description = spec.get("description", DEFAULT_DESCRIPTION[fault])
        body: dict[str, Any] = {
            "ok": False,
            "error_code": FAULT_STATUS[fault],
            "description": description,
        }
        if fault == "flood":
            body["parameters"] = {"retry_after": int(spec["retry_after"])}
        return FAULT_STATUS[fault], body

    def _default_result(self, method: str, payload: dict[str, str]) -> Any:
        if method == "getme":
            return dict(BOT_USER_FULL)
        if method == "getwebhookinfo":
            with self._lock:
                pending = len(self._updates)
            return {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": pending,
            }
        if method == "getupdates":
            return self._collect_updates(payload)
        if method == "sendmessage":
            return self._echo_message(payload)
        if method in ("setmessagereaction", "sendchataction"):
            return True
        raise _UnknownMethod(method)

    def _collect_updates(self, payload: dict[str, str]) -> list[dict[str, Any]]:
        """Telegram offset semantics: ``offset`` confirms smaller IDs.

        Pending updates survive until a getUpdates with a higher offset
        confirms them; the response itself never confirms anything.
        """
        offset = int(payload["offset"]) if payload.get("offset") else None
        limit = int(payload.get("limit", 100))
        timeout = float(payload.get("timeout", 0)) or 0.0
        deadline = time.monotonic() + min(timeout, 50.0)
        with self._cond:
            if offset is not None:
                self._updates = [u for u in self._updates if u["update_id"] >= offset]
            while not self._stopped.is_set():
                candidates = [
                    u
                    for u in self._updates
                    if offset is None or u["update_id"] >= offset
                ]
                if candidates:
                    return [json.loads(json.dumps(u)) for u in candidates[:limit]]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._cond.wait(remaining)
            return []

    def _echo_message(self, payload: dict[str, str]) -> dict[str, Any]:
        chat_id = int(payload.get("chat_id", "0"))
        message: dict[str, Any] = {
            "message_id": 0,
            "from": dict(BOT_USER),
            "chat": {"id": chat_id, "type": chat_type_for(chat_id)},
            "date": FIXED_DATE,
            "text": payload.get("text", ""),
        }
        with self._lock:
            message["message_id"] = self._next_message_id
            self._next_message_id += 1
        if payload.get("message_thread_id"):
            message["message_thread_id"] = int(payload["message_thread_id"])
            message["is_topic_message"] = True
        return message


class _UnknownMethod(Exception):
    pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def fake(self) -> TelegramFake:
        return self.server.fake  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        parts = urlsplit(self.path)
        if parts.path == "/__control/state":
            self._write_json(200, self.fake.state())
        elif parts.path == "/__control/log":
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            entries = self.fake.log(
                method=query.get("method"),
                since=int(query.get("since", 0)),
                limit=int(query["limit"]) if query.get("limit") else None,
            )
            self._write_json(
                200,
                {
                    "entries": [
                        {
                            "seq": entry.seq,
                            "method": entry.method,
                            "payload": entry.payload,
                            "status": entry.status,
                            "responded": entry.responded,
                        }
                        for entry in entries
                    ]
                },
            )
        else:
            self._write_json(
                404, {"ok": False, "error_code": 404, "description": "Not Found"}
            )

    def do_POST(self) -> None:  # noqa: N802 (stdlib naming)
        parts = urlsplit(self.path)
        body = self._read_body()
        if parts.path.startswith("/__control/"):
            self._serve_control(parts.path, body)
            return
        match = _BOT_PATH.match(parts.path)
        if match is None:
            self._write_json(
                404, {"ok": False, "error_code": 404, "description": "Not Found"}
            )
            return
        token, raw_method = match.group("token"), match.group("method").lower()
        payload = _parse_form(body, self.headers.get("Content-Type", ""))
        if token != self.fake.token:
            record = self.fake._record(raw_method, payload)
            record.responded = True
            record.status = 401
            self._write_json(
                401,
                {
                    "ok": False,
                    "error_code": 401,
                    "description": "Unauthorized: invalid bot token",
                },
            )
            return
        record = self.fake._record(raw_method, payload)
        try:
            status, response = self.fake._serve_bot_method(raw_method, payload)
        except _UnknownMethod:
            status, response = 404, {
                "ok": False,
                "error_code": 404,
                "description": f"Not Found: method {raw_method!r} is not served",
            }
        record.responded = True
        record.status = status
        self._write_json(status, response)

    def _serve_control(self, path: str, body: bytes) -> None:
        data: dict[str, Any] = {}
        if body:
            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._write_json(
                    400,
                    {"ok": False, "error_code": 400, "description": "Bad control JSON"},
                )
                return
        fake = self.fake
        if path == "/__control/reset":
            fake.reset()
            self._write_json(200, {"ok": True, "result": fake.state()})
        elif path == "/__control/script":
            try:
                fake.script(data["method"], data.get("responses", []))
            except (KeyError, ValueError) as exc:
                self._write_json(
                    400, {"ok": False, "error_code": 400, "description": str(exc)}
                )
                return
            self._write_json(200, {"ok": True, "result": fake.state()})
        elif path == "/__control/updates":
            try:
                assigned = []
                if "build" in data:
                    assigned.append(
                        fake.queue_update(fake.build_update(**data["build"]))
                    )
                for update in data.get("updates", []):
                    assigned.append(fake.queue_update(update))
                if "update" in data:
                    assigned.append(fake.queue_update(data["update"]))
            except (TypeError, ValueError) as exc:
                self._write_json(
                    400, {"ok": False, "error_code": 400, "description": str(exc)}
                )
                return
            self._write_json(200, {"ok": True, "result": {"update_ids": assigned}})
        else:
            self._write_json(
                404, {"ok": False, "error_code": 404, "description": "Not Found"}
            )

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length) if length > 0 else b""

    def _write_json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionError, BrokenPipeError):
            pass  # the client gave up (e.g. injected timeout); keep the record

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # keep the fake silent; the recorded log is the evidence


_BOT_PATH = re.compile(r"^/bot(?P<token>[^/]+)/(?P<method>[A-Za-z_]+)$")


def _parse_form(body: bytes, content_type: str) -> dict[str, str]:
    """Parse the form payload aiogram sends (multipart or urlencoded)."""
    if content_type.startswith("multipart/"):
        envelope = BytesParser(policy=HTTP_POLICY).parsebytes(
            b"Content-Type: "
            + content_type.encode("ascii", "replace")
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + body
        )
        payload: dict[str, str] = {}
        for part in envelope.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if name is None:
                continue
            raw = part.get_payload(decode=True)
            payload[name] = (raw or b"").decode("utf-8", "replace")
        return payload
    if content_type.startswith("application/x-www-form-urlencoded"):
        return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
    return {}


def main() -> None:
    parser = argparse.ArgumentParser(description="Lab fake Telegram Bot API")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token", default=DEFAULT_TOKEN)
    args = parser.parse_args()
    fake = TelegramFake(host=args.host, port=args.port, token=args.token).start()
    print(f"lab fake telegram listening on {fake.base_url}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        fake.stop()


if __name__ == "__main__":
    main()
