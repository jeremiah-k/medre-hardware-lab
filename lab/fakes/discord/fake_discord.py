#!/usr/bin/env python3
"""Scriptable fake Discord service for the MEDRE hardware lab.

Implements exactly the surface the medre Discord adapter (hikari 2.7.0)
exercises at its qualification head:

REST (prefix ``/api/v10``, hikari 2.7.0 ``impl/rest.py``):

- ``GET  /gateway/bot``                              -- gateway bootstrap URL
- ``GET  /channels/{id}``                            -- startup channel validation
- ``POST /channels/{id}/typing``                     -- typing pulse
- ``POST /channels/{id}/messages``                   -- send (nonce deduped)
- ``PATCH /channels/{id}/messages/{id}``             -- native edit
- ``DELETE /channels/{id}/messages/{id}``            -- native delete
- ``PUT  /channels/{id}/messages/{id}/reactions/{emoji}/@me``
                                                     -- native reaction, custom
                                                       emoji as the ``name:id``
                                                       REST form

Anything else is answered 404 and recorded, so a surface gap is visible in
the evidence log instead of silently served.

Gateway (hikari 2.7.0 ``impl/shard.py``): HELLO -> IDENTIFY -> READY,
heartbeats with HEARTBEAT_ACK, JSON dispatches, RESUME support, and the
transport compression hikari negotiates (``zlib-stream`` framing, or
``zstd-stream`` when the client negotiated it and a zstd compressor is
importable).

Dispatches (adapter subscriptions, ``session.py:340-350``): ``READY``,
``MESSAGE_CREATE``, ``MESSAGE_UPDATE``, ``MESSAGE_DELETE``, ``TYPING_START``,
``MESSAGE_REACTION_ADD``, ``MESSAGE_REACTION_REMOVE``,
``MESSAGE_REACTION_REMOVE_ALL``, ``MESSAGE_REACTION_REMOVE_EMOJI``. A native
edit, delete, or reaction the relay performs itself echoes back on the
gateway exactly as Discord echoes it (the adapter filters its own identity).

Every Discord-facing call is appended to a queryable log. A control API on
its own port scripts responses and injects faults (400/403/404/429 with
``retry_after``, response stall) and injects gateway events.

Stdlib only. Runs in-process (``FakeDiscord``) or standalone
(``python fake_discord.py``); the container entry point binds 0.0.0.0 on
18080 (REST), 18081 (gateway), 18082 (control).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import fnmatch
import hashlib
import itertools
import json
import logging
import signal
import sys
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

_LOGGER = logging.getLogger("lab.fake_discord")

REST_DEFAULT_PORT = 18080
GATEWAY_DEFAULT_PORT = 18081
CONTROL_DEFAULT_PORT = 18082

DEFAULT_CHANNEL_ID = "123456789012345678"
GUILD_ID = "900000000000000001"
BOT_USER_ID = "900000000000000101"
APPLICATION_ID = "900000000000000201"
_CUSTOM_HUMAN_ID = 900000000000000301

_ID_BASE = 1_100_000_000_000_000_000
_LOG_CAPACITY = 10_000
_MAX_BODY_BYTES = 16 * 1024 * 1024
_IDLE_TIMEOUT_S = 120.0

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ZLIB_SUFFIX = b"\x00\x00\xff\xff"

_GATEWAY_VERSION = 10

_OP_DISPATCH = 0
_OP_HEARTBEAT = 1
_OP_IDENTIFY = 2
_OP_RESUME = 6
_OP_HELLO = 10
_OP_HEARTBEAT_ACK = 11
_OP_INVALID_SESSION = 9

_TEXT_JSON_HEADERS = {"Content-Type": "application/json"}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class _Snowflakes:
    """Deterministic monotonic id minter: fixed base, never wall-clock."""

    def __init__(self, base: int = _ID_BASE) -> None:
        self._counter = itertools.count(base)

    def next(self) -> int:
        return next(self._counter)

    def next_str(self) -> str:
        return str(next(self._counter))


# --------------------------------------------------------------------------
# Minimal HTTP/1.1 server over asyncio streams (enough for hikari/aiohttp:
# Content-Length bodies, keep-alive, 100-continue, no chunked bodies).
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    target: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def json(cls, status: int, payload: Any, headers: dict[str, str] | None = None) -> "HttpResponse":
        return cls(status, json.dumps(payload).encode(), {**(headers or {})})

    @classmethod
    def no_content(cls) -> "HttpResponse":
        return cls(204)


_REASONS = {
    101: "Switching Protocols",
    200: "OK",
    204: "No Content",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    411: "Length Required",
    413: "Payload Too Large",
    429: "Too Many Requests",
    500: "Internal Server Error",
}


def _json_response(status: int, payload: Any) -> HttpResponse:
    return HttpResponse.json(status, payload, _TEXT_JSON_HEADERS)


async def _read_http_message(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> HttpRequest | None:
    try:
        request_line = await asyncio.wait_for(reader.readline(), _IDLE_TIMEOUT_S)
    except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
        return None
    if not request_line or request_line in (b"\r\n", b"\n"):
        return None
    parts = request_line.decode("latin-1", "replace").strip().split()
    if len(parts) != 3:
        return None
    method, target, _version = parts
    headers: dict[str, str] = {}
    for _ in range(100):
        line = await asyncio.wait_for(reader.readline(), _IDLE_TIMEOUT_S)
        if not line or line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode("latin-1", "replace").partition(":")
        headers[name.strip().lower()] = value.strip()
    else:
        return None
    if headers.get("expect", "").lower() == "100-continue":
        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        await writer.drain()
    body = b""
    raw_length = headers.get("content-length")
    if raw_length is not None:
        length = int(raw_length)
        if length < 0 or length > _MAX_BODY_BYTES:
            return None
        body = await asyncio.wait_for(reader.readexactly(length), _IDLE_TIMEOUT_S)
    parsed = urllib.parse.urlsplit(target)
    query = dict(urllib.parse.parse_qsl(parsed.query))
    return HttpRequest(
        method=method.upper(),
        target=target,
        path=urllib.parse.unquote(parsed.path),
        query=query,
        headers=headers,
        body=body,
    )


def _write_http_response(
    writer: asyncio.StreamWriter, status: int, headers: dict[str, str], body: bytes
) -> None:
    reason = _REASONS.get(status, "Unknown")
    lines = [f"HTTP/1.1 {status} {reason}"]
    if status != 204:
        lines.append(f"Content-Length: {len(body)}")
        content_type = headers.get("Content-Type")
        if content_type:
            lines.append(f"Content-Type: {content_type}")
    lines.append("Connection: keep-alive")
    head = "\r\n".join(lines) + "\r\n\r\n"
    writer.write(head.encode("latin-1"))
    if status != 204:
        writer.write(body)


class _HttpServer:
    """One port, one handler; optional websocket upgrade hijack."""

    def __init__(
        self,
        host: str,
        port: int,
        handler: Any,
        upgrade_handler: Any = None,
    ) -> None:
        self.host = host
        self.port = port
        self._handler = handler
        self._upgrade_handler = upgrade_handler
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Future[None]] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._serve, self.host, self.port, reuse_address=True
        )

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for task in self._tasks:
            task.cancel()
        for task in list(self._tasks):
            try:
                await task
            except (asyncio.CancelledError, ConnectionError, TimeoutError):
                pass
        self._tasks.clear()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        current = asyncio.current_task()
        if current is not None:
            self._tasks.add(current)
        try:
            while True:
                request = await _read_http_message(reader, writer)
                if request is None:
                    break
                if self._upgrade_handler is not None and request.headers.get(
                    "upgrade", ""
                ).lower() == "websocket":
                    await self._upgrade_handler(request, reader, writer)
                    return
                try:
                    response = await self._handler(request)
                except Exception:
                    _LOGGER.exception("fake discord handler failed for %s", request.target)
                    response = _json_response(500, {"message": "Internal Server Error", "code": 0})
                body = response.body or b""
                _write_http_response(writer, response.status, response.headers, body)
                await writer.drain()
                if request.headers.get("connection", "").lower() == "close":
                    break
        except (ConnectionError, TimeoutError):
            pass
        finally:
            if current is not None:
                self._tasks.discard(current)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, TimeoutError):
                pass


# --------------------------------------------------------------------------
# Minimal RFC 6455 websocket server (server->client unmasked, client frames
# unmasked here; text/binary/ping/pong/close, single-frame messages).
# --------------------------------------------------------------------------


class WebSocketConnection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self._closing = False

    async def _read_frame(self) -> tuple[int, bytes, bool] | None:
        try:
            header = await self.reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        fin = bool(header[0] & 0x80)
        opcode = header[0] & 0x0F
        masked = bool(header[1] & 0x80)
        length = header[1] & 0x7F
        if length == 126:
            length = int.from_bytes(await self.reader.readexactly(2), "big")
        elif length == 127:
            length = int.from_bytes(await self.reader.readexactly(8), "big")
        if length > _MAX_BODY_BYTES:
            return None
        mask = await self.reader.readexactly(4) if masked else None
        payload = await self.reader.readexactly(length) if length else b""
        if mask is not None:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return opcode, payload, fin

    async def receive(self) -> tuple[int, bytes] | None:
        """Next complete message: (opcode, payload). None on close/EOF."""
        buffer = b""
        while True:
            frame = await self._read_frame()
            if frame is None:
                return None
            opcode, payload, fin = frame
            if opcode == 8:  # close
                await self._send_frame(8, payload[:2])
                return None
            if opcode == 9:  # ping
                await self._send_frame(10, payload)
                continue
            if opcode == 10:  # pong
                continue
            if opcode in (1, 2):
                buffer = payload
                if fin:
                    return opcode, buffer
            elif opcode == 0:
                buffer += payload
                if fin:
                    return 1, buffer
            # unknown opcode: ignore

    async def send(self, opcode: int, payload: bytes) -> None:
        await self._send_frame(opcode, payload)

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header += length.to_bytes(2, "big")
        else:
            header.append(127)
            header += length.to_bytes(8, "big")
        self.writer.write(bytes(header) + payload)
        await self.writer.drain()

    async def send_text(self, text: str) -> None:
        await self.send(1, text.encode())

    async def send_binary(self, data: bytes) -> None:
        await self.send(2, data)

    async def close(self, code: int = 1000) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            await self._send_frame(8, code.to_bytes(2, "big"))
        except (ConnectionError, TimeoutError):
            return
        self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), 5)
        except (ConnectionError, TimeoutError, asyncio.TimeoutError):
            pass


def _ws_accept(key: str) -> str:
    digest = hashlib.sha1((key + _WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


async def _perform_upgrade(request: HttpRequest, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> WebSocketConnection:
    key = request.headers.get("sec-websocket-key", "")
    accept = _ws_accept(key)
    head = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    )
    writer.write(head.encode("latin-1"))
    await writer.drain()
    return WebSocketConnection(reader, writer)


# --------------------------------------------------------------------------
# State, faults, log
# --------------------------------------------------------------------------


@dataclass(slots=True)
class Fault:
    id: int
    method: str
    path_pattern: str
    status: int
    retry_after: float
    message: str | None
    code: int | None
    delay_ms: int
    times: int
    hits: int = 0

    def matches(self, method: str, path: str) -> bool:
        return self.method == method and fnmatch.fnmatch(path, self.path_pattern)

    def error_body(self) -> dict[str, Any]:
        message = self.message or {
            400: "Invalid Form Body",
            403: "Missing Access",
            404: "Unknown Message",
            429: "You are being rate limited.",
        }.get(self.status, "Error")
        code = self.code if self.code is not None else {
            400: 50035,
            403: 50001,
            404: 10008,
            429: 0,
        }.get(self.status, 0)
        body: dict[str, Any] = {"message": message, "code": code}
        if self.status == 429:
            body["retry_after"] = self.retry_after
            body["global"] = False
        return body


@dataclass(slots=True)
class Channel:
    id: str
    name: str
    guild_id: str

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": 0,
            "guild_id": self.guild_id,
            "name": self.name,
            "position": 0,
            "permission_overwrites": [],
            "topic": None,
            "nsfw": False,
            "last_message_id": None,
            "rate_limit_per_user": 0,
            "parent_id": None,
            "flags": 0,
        }


@dataclass(slots=True)
class Message:
    id: str
    channel_id: str
    guild_id: str
    author: dict[str, Any]
    member: dict[str, Any]
    content: str
    timestamp: str
    edited_timestamp: str | None = None
    nonce: str | None = None
    message_reference: dict[str, Any] | None = None

    def to_json(self, include_member: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "channel_id": self.channel_id,
            "guild_id": self.guild_id,
            "author": dict(self.author),
            "content": self.content,
            "timestamp": self.timestamp,
            "edited_timestamp": self.edited_timestamp,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "type": 0,
            "flags": 0,
        }
        if include_member:
            payload["member"] = dict(self.member)
        if self.nonce is not None:
            payload["nonce"] = self.nonce
        if self.message_reference is not None:
            payload["message_reference"] = dict(self.message_reference)
        return payload


@dataclass(slots=True)
class GatewayClient:
    connection: WebSocketConnection
    session_id: str
    framing: str
    compressor: Any = None
    gateway_seq: int = 0


class FakeDiscord:
    """The fake service: REST + gateway + control, in-process or standalone."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        rest_port: int = REST_DEFAULT_PORT,
        gateway_port: int = GATEWAY_DEFAULT_PORT,
        control_port: int = CONTROL_DEFAULT_PORT,
        advertise_gateway_host: str | None = None,
        heartbeat_interval_ms: int = 30_000,
    ) -> None:
        self.host = host
        self.rest_port = rest_port
        self.gateway_port = gateway_port
        self.control_port = control_port
        self.advertise_gateway_host = advertise_gateway_host or (
            "127.0.0.1" if host in ("0.0.0.0", "::") else host
        )
        self.heartbeat_interval_ms = heartbeat_interval_ms
        self.rest_url = f"http://{self.host}:{rest_port}/api/v10"
        self._ids = _Snowflakes()
        self._next_human_id = itertools.count(_CUSTOM_HUMAN_ID)
        self._custom_users: dict[str, str] = {}
        self._session_counter = itertools.count(1)
        self._guild_id = GUILD_ID
        self.bot_user = self._make_user(BOT_USER_ID, "medre-lab-bot", is_bot=True)
        self._channels: dict[str, Channel] = {}
        self._messages: dict[str, dict[str, Message]] = {}
        self._reactions: dict[tuple[str, str], dict[str, set[str]]] = {}
        self._nonces: dict[tuple[str, str], str] = {}
        self._faults: list[Fault] = []
        self._fault_ids = itertools.count(1)
        self._log: list[dict[str, Any]] = []
        self._log_seq = itertools.count(1)
        self._log_dropped = 0
        self._clients: list[GatewayClient] = []
        self._sessions: dict[str, GatewayClient] = {}
        self._rest_server: _HttpServer | None = None
        self._gateway_server: _HttpServer | None = None
        self._control_server: _HttpServer | None = None
        self._started = False

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        self._seed_default_world()
        self._rest_server = _HttpServer(self.host, self.rest_port, self._handle_rest)
        self._gateway_server = _HttpServer(
            self.host, self.gateway_port, self._handle_rejected_upgrade, self._handle_gateway_upgrade
        )
        self._control_server = _HttpServer(self.host, self.control_port, self._handle_control)
        for server in (self._rest_server, self._gateway_server, self._control_server):
            await server.start()
        self._started = True

    async def close(self) -> None:
        for client in list(self._clients):
            await client.connection.close(1001)
        self._clients.clear()
        for server in (self._control_server, self._gateway_server, self._rest_server):
            if server is not None:
                await server.close()
        self._started = False

    def _seed_default_world(self) -> None:
        self._channels[DEFAULT_CHANNEL_ID] = Channel(
            DEFAULT_CHANNEL_ID, "general", self._guild_id
        )

    # -- identity helpers --------------------------------------------------

    def _make_user(self, user_id: str, username: str, *, is_bot: bool = False) -> dict[str, Any]:
        return {
            "id": user_id,
            "username": username,
            "discriminator": "0",
            "global_name": None,
            "avatar": None,
            "bot": is_bot,
            "system": False,
            "flags": 0,
            "public_flags": 0,
        }

    def _make_member(self, user: dict[str, Any]) -> dict[str, Any]:
        return {
            "user": dict(user),
            "nick": None,
            "avatar": None,
            "banner": None,
            "roles": [],
            "joined_at": "2026-01-01T00:00:00.000000+00:00",
            "deaf": False,
            "mute": False,
            "flags": 0,
        }

    def _human_user(self, user_id: str | None) -> dict[str, Any]:
        if user_id is not None:
            existing = self.bot_user if user_id == BOT_USER_ID else None
            if existing is not None:
                return existing
            self._register_custom_user(user_id)
            return self._make_user(str(user_id), f"lab-user-{user_id}")
        user_id = str(next(self._next_human_id))
        self._register_custom_user(user_id)
        return self._make_user(user_id, f"lab-user-{user_id}")

    def _register_custom_user(self, user_id: str) -> None:
        # Remember the display name so a later reference stays stable.
        self._custom_users.setdefault(user_id, f"lab-user-{user_id}")

    @property
    def gateway_url(self) -> str:
        return f"ws://{self.advertise_gateway_host}:{self.gateway_port}"

    @property
    def control_url(self) -> str:
        return f"http://{self.host}:{self.control_port}"

    @property
    def connected(self) -> bool:
        return bool(self._clients)

    # -- logging -----------------------------------------------------------

    def _record(self, entry: dict[str, Any]) -> dict[str, Any]:
        entry["seq"] = next(self._log_seq)
        entry.setdefault("ts", _now_iso())
        self._log.append(entry)
        if len(self._log) > _LOG_CAPACITY:
            self._log.pop(0)
            self._log_dropped += 1
        return entry

    def log_entries(
        self,
        *,
        kind: str | None = None,
        event: str | None = None,
        method: str | None = None,
        path_glob: str | None = None,
        route: str | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        entries = []
        for entry in self._log:
            if since is not None and entry["seq"] <= since:
                continue
            if kind is not None and entry.get("kind") != kind:
                continue
            if event is not None:
                # Dispatch records carry the event in "t"; gateway lifecycle
                # records carry it in "event". Match either.
                observed = entry.get("t") if entry.get("kind") == "dispatch" else entry.get("event")
                if observed != event:
                    continue
            if route is not None and entry.get("route") != route:
                continue
            if method is not None and entry.get("method") != method:
                continue
            if path_glob is not None and not fnmatch.fnmatch(
                entry.get("path", ""), path_glob
            ):
                continue
            entries.append(entry)
        if limit is not None:
            entries = entries[:limit]
        return entries

    async def wait_for_log(
        self, predicate: Any, timeout: float = 10.0, poll: float = 0.05
    ) -> dict[str, Any] | None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            for entry in reversed(self._log):
                if predicate(entry):
                    return entry
            await asyncio.sleep(poll)
        return None

    def clear_log(self) -> None:
        self._log.clear()

    # -- faults ------------------------------------------------------------

    def script_fault(
        self,
        method: str,
        path_pattern: str,
        *,
        status: int = 429,
        retry_after: float = 1.0,
        message: str | None = None,
        code: int | None = None,
        delay_ms: int = 0,
        times: int = 1,
    ) -> int:
        """Script a fault for matching REST calls. status 0 = succeed after delay."""
        fault = Fault(
            id=next(self._fault_ids),
            method=method.upper(),
            path_pattern=path_pattern,
            status=status,
            retry_after=retry_after,
            message=message,
            code=code,
            delay_ms=delay_ms,
            times=times,
        )
        self._faults.append(fault)
        return fault.id

    def clear_faults(self) -> None:
        self._faults.clear()

    def _apply_faults(self, method: str, path: str) -> Fault | None:
        applied: Fault | None = None
        survivors: list[Fault] = []
        for fault in self._faults:
            consumed = False
            if applied is None and fault.matches(method, path):
                fault.hits += 1
                if fault.times == 0 or fault.hits <= fault.times:
                    applied = fault
                    consumed = fault.times != 0 and fault.hits >= fault.times
            if not consumed:
                survivors.append(fault)
        self._faults = survivors
        return applied

    # -- REST surface ------------------------------------------------------

    async def _handle_rest(self, request: HttpRequest) -> HttpResponse:
        path = request.path
        prefix = "/api/v10"
        if path == prefix or path.startswith(prefix + "/"):
            path = path[len(prefix):] or "/"
        else:
            return _json_response(404, {"message": "Unknown API route", "code": 0})

        entry: dict[str, Any] = {
            "kind": "rest",
            "method": request.method,
            "path": request.path,
            "query": request.query,
            "route": self._classify(request.method, path),
        }
        fault = self._apply_faults(request.method, request.path)
        if fault is not None:
            entry["fault"] = {
                "id": fault.id,
                "status": fault.status,
                "delay_ms": fault.delay_ms,
                "retry_after": fault.retry_after if fault.status == 429 else None,
            }
        # The call is logged at arrival and the same record is completed when
        # handling finishes, so a stalled response is visible while stalled.
        self._record(entry)
        if not self._check_auth(request, entry):
            entry["status"] = 401
            return _json_response(401, {"message": "Unauthorized", "code": 0})
        if fault is not None:
            if fault.delay_ms:
                await asyncio.sleep(fault.delay_ms / 1000.0)
            if fault.status:
                entry["status"] = fault.status
                return _json_response(fault.status, fault.error_body())
        route, response = await self._route_rest(request, path, entry)
        entry["route"] = route
        entry["status"] = response.status
        return response

    def _check_auth(self, request: HttpRequest, entry: dict[str, Any]) -> bool:
        authorization = request.headers.get("authorization", "")
        entry["auth"] = f"{authorization[:8]}..." if authorization else None
        return authorization.startswith("Bot ") and len(authorization) > 8

    def _classify(self, method: str, path: str) -> str:
        """The route name for a call, whatever later handling does with it."""
        parts = [part for part in path.split("/") if part]
        if method == "GET" and parts == ["gateway", "bot"]:
            return "gateway_bot"
        if parts and parts[0] == "channels" and len(parts) >= 2:
            rest = parts[2:]
            channel_routes = {
                ("GET", ()): "get_channel",
                ("POST", ("typing",)): "trigger_typing",
                ("POST", ("messages",)): "create_message",
            }
            if (method, tuple(rest)) in channel_routes:
                return channel_routes[(method, tuple(rest))]
            if len(rest) == 2 and rest[0] == "messages" and method in ("PATCH", "DELETE"):
                return "edit_message" if method == "PATCH" else "delete_message"
            if (
                len(rest) == 5
                and rest[0] == "messages"
                and rest[2] == "reactions"
                and rest[4] == "@me"
                and method == "PUT"
            ):
                return "add_reaction"
        return "unknown"

    async def _route_rest(
        self, request: HttpRequest, path: str, entry: dict[str, Any]
    ) -> tuple[str, HttpResponse]:
        body = self._parse_body(request, entry)
        parts = [part for part in path.split("/") if part]
        route = entry["route"]

        if route == "gateway_bot":
            return route, _json_response(
                200,
                {
                    "url": self.gateway_url,
                    "shards": 1,
                    "session_start_limit": {
                        "total": 1000,
                        "remaining": 1000,
                        "reset_after": 0,
                        "max_concurrency": 1,
                    },
                },
            )
        if route == "unknown":
            return route, _json_response(404, {"message": "Unknown API route", "code": 0})

        channel_id = parts[1]
        if route == "get_channel":
            return route, self._get_channel(channel_id)
        if route == "trigger_typing":
            return route, self._trigger_typing(channel_id)
        if route == "create_message":
            return route, self._create_message(channel_id, body, entry)
        if route == "edit_message":
            return route, self._edit_message(channel_id, parts[3], body, entry)
        if route == "delete_message":
            return route, self._delete_message(channel_id, parts[3])
        if route == "add_reaction":
            return route, self._add_reaction(channel_id, parts[3], parts[5], entry)
        return route, _json_response(404, {"message": "Unknown API route", "code": 0})

    def _parse_body(self, request: HttpRequest, entry: dict[str, Any]) -> dict[str, Any]:
        if not request.body:
            return {}
        try:
            body = json.loads(request.body)
        except ValueError:
            return {}
        if isinstance(body, dict):
            entry["body"] = body
            return body
        return {}

    def _channel_or_404(self, channel_id: str) -> HttpResponse | None:
        if channel_id not in self._channels:
            return _json_response(404, {"message": "Unknown Channel", "code": 10003})
        return None

    def _get_channel(self, channel_id: str) -> HttpResponse:
        missing = self._channel_or_404(channel_id)
        if missing is not None:
            return missing
        return _json_response(200, self._channels[channel_id].to_json())

    def _trigger_typing(self, channel_id: str) -> HttpResponse:
        missing = self._channel_or_404(channel_id)
        if missing is not None:
            return missing
        return HttpResponse.no_content()

    def _create_message(
        self, channel_id: str, body: dict[str, Any], entry: dict[str, Any]
    ) -> HttpResponse:
        missing = self._channel_or_404(channel_id)
        if missing is not None:
            return missing
        nonce = body.get("nonce")
        enforce_nonce = bool(body.get("enforce_nonce"))
        if nonce is not None and enforce_nonce:
            existing = self._nonces.get((channel_id, str(nonce)))
            if existing is not None:
                entry["deduped"] = True
                entry["message_id"] = existing
                return _json_response(200, self._messages[channel_id][existing].to_json())

        content = body.get("content")
        content = content if isinstance(content, str) else "" if content is None else str(content)
        reference = body.get("message_reference")
        reply_target = None
        if isinstance(reference, dict):
            reply_target = str(reference.get("message_id"))
        stored_reference = None
        if reply_target is not None:
            target = self._messages.get(channel_id, {}).get(reply_target)
            must_exist = bool(reference.get("fail_if_not_exists", True))
            if target is not None:
                stored_reference = {
                    "type": 0,
                    "message_id": reply_target,
                    "channel_id": channel_id,
                    "guild_id": self._guild_id,
                }
            elif must_exist:
                return _json_response(404, {"message": "Unknown Message", "code": 10008})
            # fail_if_not_exists=False degrades to a plain message like Discord.

        message = Message(
            id=self._ids.next_str(),
            channel_id=channel_id,
            guild_id=self._guild_id,
            author=dict(self.bot_user),
            member=self._make_member(self.bot_user),
            content=content,
            timestamp=_now_iso(),
            nonce=str(nonce) if nonce is not None else None,
            message_reference=stored_reference,
        )
        entry["deduped"] = False
        self._messages.setdefault(channel_id, {})[message.id] = message
        if nonce is not None and enforce_nonce:
            self._nonces[(channel_id, str(nonce))] = message.id
        entry["message_id"] = message.id
        # Discord never dispatches MESSAGE_CREATE for a bot's own REST send,
        # so the fake must not either: the adapter's own-message filter is
        # exercised through injected ingress instead.
        return _json_response(200, message.to_json())

    def _edit_message(
        self,
        channel_id: str,
        message_id: str,
        body: dict[str, Any],
        entry: dict[str, Any],
    ) -> HttpResponse:
        message = self._messages.get(channel_id, {}).get(message_id)
        if message is None:
            return _json_response(404, {"message": "Unknown Message", "code": 10008})
        content = body.get("content")
        if isinstance(content, str):
            message.content = content
        message.edited_timestamp = _now_iso()
        entry["message_id"] = message.id
        self._broadcast_dispatch("MESSAGE_UPDATE", message.to_json())
        return _json_response(200, message.to_json())

    def _delete_message(self, channel_id: str, message_id: str) -> HttpResponse:
        message = self._messages.get(channel_id, {}).get(message_id)
        if message is None:
            return _json_response(404, {"message": "Unknown Message", "code": 10008})
        del self._messages[channel_id][message_id]
        self._reactions.pop((channel_id, message_id), None)
        self._broadcast_dispatch(
            "MESSAGE_DELETE",
            {
                "id": message_id,
                "channel_id": channel_id,
                "guild_id": self._guild_id,
            },
        )
        return HttpResponse.no_content()

    def _add_reaction(
        self, channel_id: str, message_id: str, emoji_path: str, entry: dict[str, Any]
    ) -> HttpResponse:
        message = self._messages.get(channel_id, {}).get(message_id)
        if message is None:
            return _json_response(404, {"message": "Unknown Message", "code": 10008})
        emoji_name, emoji_id = self._split_emoji(emoji_path)
        entry["emoji"] = f"{emoji_name}:{emoji_id}" if emoji_id else emoji_name
        key = (channel_id, message_id)
        reactions = self._reactions.setdefault(key, {})
        bucket = reactions.setdefault(f"{emoji_name}:{emoji_id}" if emoji_id else emoji_name, set())
        bucket.add(BOT_USER_ID)
        payload = {
            "user_id": BOT_USER_ID,
            "channel_id": channel_id,
            "message_id": message_id,
            "guild_id": self._guild_id,
            "member": self._make_member(self.bot_user),
            "emoji": self._emoji_payload(emoji_name, emoji_id),
            "burst": False,
            "burst_colors": [],
            "message_author_id": message.author["id"],
        }
        self._broadcast_dispatch("MESSAGE_REACTION_ADD", payload)
        return HttpResponse.no_content()

    @staticmethod
    def _split_emoji(emoji_path: str) -> tuple[str, str | None]:
        # Discord's reaction key: a unicode emoji verbatim, a custom emoji as
        # ``name:id`` (the path segment arrives percent-encoded).
        if ":" in emoji_path:
            name, _, emoji_id = emoji_path.rpartition(":")
            if name and emoji_id.isdigit():
                return name, emoji_id
        return emoji_path, None

    @staticmethod
    def _emoji_payload(name: str, emoji_id: str | None) -> dict[str, Any]:
        return {
            "id": emoji_id,
            "name": name,
            "animated": False,
        }

    # -- gateway -----------------------------------------------------------

    async def _handle_rejected_upgrade(self, request: HttpRequest) -> HttpResponse:
        return _json_response(404, {"message": "Unknown API route", "code": 0})

    async def _handle_gateway_upgrade(
        self, request: HttpRequest, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        framing = "json"
        if request.query.get("compress") == "zstd-stream":
            framing = "zstd"
        elif request.query.get("compress") == "zlib-stream":
            framing = "zlib"
        connection = await _perform_upgrade(request, reader, writer)
        client = GatewayClient(connection=connection, session_id=self._next_session_id(), framing=framing)
        if framing == "zlib":
            client.compressor = zlib.compressobj()
        elif framing == "zstd":
            client.compressor = self._make_zstd_compressor()
            if client.compressor is None:
                await connection.close(1011)
                self._record({"kind": "gateway", "event": "connect_refused", "detail": "zstd unavailable"})
                return
        self._clients.append(client)
        self._record(
            {
                "kind": "gateway",
                "event": "connected",
                "session_id": client.session_id,
                "framing": framing,
            }
        )
        try:
            await self._gateway_session(client)
        finally:
            if client in self._clients:
                self._clients.remove(client)
            self._record(
                {
                    "kind": "gateway",
                    "event": "closed",
                    "session_id": client.session_id,
                }
            )

    @staticmethod
    def _make_zstd_compressor() -> Any:
        try:
            import compression.zstd  # noqa: PLC0415

            return compression.zstd.ZstdCompressor()
        except (ImportError, AttributeError):
            return None

    def _next_session_id(self) -> str:
        return f"fake-session-{next(self._session_counter)}"

    async def _gateway_session(self, client: GatewayClient) -> None:
        await self._send_gateway(client, None, _OP_HELLO, {
            "heartbeat_interval": self.heartbeat_interval_ms,
            "_trace": ["fake-discord-lab"],
        })
        identified = False
        while True:
            message = await client.connection.receive()
            if message is None:
                return
            opcode, payload = message
            try:
                data = json.loads(payload)
            except ValueError:
                self._record({"kind": "gateway", "event": "malformed_frame"})
                return
            op = data.get("op")
            if op == _OP_IDENTIFY:
                d = data.get("d") or {}
                self._record(
                    {
                        "kind": "gateway",
                        "event": "identify",
                        "token_prefix": str(d.get("token", ""))[:8],
                        "intents": d.get("intents"),
                    }
                )
                await self._send_dispatch(client, "READY", self._ready_payload(client.session_id))
                identified = True
            elif op == _OP_RESUME:
                session_id = (data.get("d") or {}).get("session_id")
                known = session_id in self._sessions or any(
                    c.session_id == session_id for c in self._clients
                )
                self._record(
                    {
                        "kind": "gateway",
                        "event": "resume",
                        "session_id": session_id,
                        "known": known,
                    }
                )
                if known:
                    client.session_id = session_id
                    await self._send_dispatch(client, "RESUMED", None)
                    identified = True
                else:
                    await self._send_gateway(client, None, _OP_INVALID_SESSION, False)
            elif op == _OP_HEARTBEAT:
                self._record({"kind": "gateway", "event": "heartbeat"})
                await self._send_gateway(client, None, _OP_HEARTBEAT_ACK, None)
            else:
                self._record({"kind": "gateway", "event": "unknown_op", "op": op})
            if identified:
                self._sessions[client.session_id] = client

    def _ready_payload(self, session_id: str) -> dict[str, Any]:
        return {
            "v": _GATEWAY_VERSION,
            "user": {
                **self.bot_user,
                "mfa_enabled": False,
                "email": None,
                "verified": True,
            },
            "guilds": [{"id": self._guild_id, "unavailable": False}],
            "session_id": session_id,
            "resume_gateway_url": self.gateway_url,
            "shard": [0, 1],
            "application": {"id": APPLICATION_ID, "flags": 0},
        }

    async def _send_dispatch(
        self, client: GatewayClient, t: str, d: Any, *, record: bool = True
    ) -> None:
        if record:
            self._record(
                {"kind": "dispatch", "t": t, "d": d, "session_id": client.session_id}
            )
        client.gateway_seq += 1
        await self._send_gateway(client, {"t": t, "d": d, "s": client.gateway_seq}, _OP_DISPATCH, None, envelope=False, record=False)

    async def _send_gateway(
        self,
        client: GatewayClient,
        dispatch: dict[str, Any] | None,
        op: int,
        d: Any,
        *,
        envelope: bool = True,
        record: bool = True,
    ) -> None:
        payload: dict[str, Any] = {"t": None, "s": None, "op": op, "d": d}
        if not envelope and dispatch is not None:
            payload = {**dispatch, "op": op}
        text = json.dumps(payload, separators=(",", ":"))
        if record:
            self._record({"kind": "gateway", "event": "sent", "op": op})
        if client.framing == "json":
            await client.connection.send_text(text)
        elif client.framing == "zlib":
            compressor: Any = client.compressor
            frame = compressor.compress(text.encode()) + compressor.flush(zlib.Z_SYNC_FLUSH)
            if not frame.endswith(_ZLIB_SUFFIX):
                frame += _ZLIB_SUFFIX
            await client.connection.send_binary(frame)
        else:
            frame = client.compressor.compress(text.encode())
            await client.connection.send_binary(frame)

    async def broadcast_dispatch(self, t: str, d: Any) -> None:
        self._broadcast_dispatch(t, d)

    def _broadcast_dispatch(self, t: str, d: Any) -> None:
        # Recorded once per dispatch, client or no client: an injected event
        # with nobody connected is still evidence of what the fake emitted.
        self._record({"kind": "dispatch", "t": t, "d": d})
        for client in list(self._clients):
            task = asyncio.ensure_future(
                self._send_dispatch(client, t, d, record=False)
            )
            _PENDING_SENDS.add(task)
            task.add_done_callback(_PENDING_SENDS.discard)

    async def close_gateway(self, code: int = 1000) -> None:
        """Drop every connected gateway client; hikari reconnects/resumes."""
        for client in list(self._clients):
            self._record(
                {
                    "kind": "gateway",
                    "event": "forced_close",
                    "session_id": client.session_id,
                }
            )
            await client.connection.close(code)
        self._clients.clear()

    # -- injected gateway events -------------------------------------------

    def inject_message(
        self,
        channel_id: str = DEFAULT_CHANNEL_ID,
        content: str = "hello from the lab",
        *,
        author_id: str | None = None,
        reply_to: str | None = None,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        """Store one inbound human message and dispatch MESSAGE_CREATE."""
        if channel_id not in self._channels:
            raise ValueError(f"unknown channel {channel_id!r}; add it first")
        author = self._human_user(author_id)
        stored_reference = None
        if reply_to is not None:
            target = self._messages.get(channel_id, {}).get(reply_to)
            if target is None:
                raise ValueError(f"unknown reply target {reply_to!r}")
            stored_reference = {
                "type": 0,
                "message_id": reply_to,
                "channel_id": channel_id,
                "guild_id": self._guild_id,
            }
        message = Message(
            id=message_id or self._ids.next_str(),
            channel_id=channel_id,
            guild_id=self._guild_id,
            author=author,
            member=self._make_member(author),
            content=content,
            timestamp=_now_iso(),
            message_reference=stored_reference,
        )
        self._messages.setdefault(channel_id, {})[message.id] = message
        self._broadcast_dispatch("MESSAGE_CREATE", message.to_json())
        return message.to_json()

    def inject_typing(
        self, channel_id: str = DEFAULT_CHANNEL_ID, user_id: str | None = None
    ) -> None:
        author = self._human_user(user_id)
        self._broadcast_dispatch(
            "TYPING_START",
            {
                "channel_id": channel_id,
                "guild_id": self._guild_id,
                "user_id": author["id"],
                "timestamp": int(time.time()),
                "member": self._make_member(author),
            },
        )

    def inject_reaction(
        self,
        channel_id: str,
        message_id: str,
        *,
        emoji_name: str,
        emoji_id: str | None = None,
        user_id: str | None = None,
        action: str = "add",
        burst: bool = False,
    ) -> None:
        if action == "add":
            author = self._human_user(user_id)
            emoji_payload = self._emoji_payload(emoji_name, emoji_id)
            if message_id not in self._messages.get(channel_id, {}):
                raise ValueError(f"unknown message {message_id!r}")
            reactions = self._reactions.setdefault((channel_id, message_id), {})
            bucket = reactions.setdefault(
                f"{emoji_name}:{emoji_id}" if emoji_id else emoji_name, set()
            )
            bucket.add(author["id"])
            self._broadcast_dispatch(
                "MESSAGE_REACTION_ADD",
                {
                    "user_id": author["id"],
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "guild_id": self._guild_id,
                    "member": self._make_member(author),
                    "emoji": emoji_payload,
                    "burst": burst,
                    "burst_colors": [],
                    "message_author_id": BOT_USER_ID,
                },
            )
            return
        if action == "remove":
            actor = self._human_user(user_id)
            self._broadcast_dispatch(
                "MESSAGE_REACTION_REMOVE",
                {
                    "user_id": actor["id"],
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "guild_id": self._guild_id,
                    "emoji": self._emoji_payload(emoji_name, emoji_id),
                    "burst": burst,
                },
            )
            return
        if action == "remove_all":
            self._broadcast_dispatch(
                "MESSAGE_REACTION_REMOVE_ALL",
                {
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "guild_id": self._guild_id,
                },
            )
            return
        if action == "remove_emoji":
            self._broadcast_dispatch(
                "MESSAGE_REACTION_REMOVE_EMOJI",
                {
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "guild_id": self._guild_id,
                    "emoji": self._emoji_payload(emoji_name, emoji_id),
                },
            )
            return
        raise ValueError(f"unknown reaction action {action!r}")

    def inject_edit(
        self,
        channel_id: str,
        message_id: str,
        content: str,
        *,
        author_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply one human edit to a stored message and dispatch MESSAGE_UPDATE."""
        message = self._messages.get(channel_id, {}).get(message_id)
        if message is None:
            raise ValueError(f"unknown message {message_id!r}")
        message.content = content
        message.edited_timestamp = _now_iso()
        if author_id is not None:
            author = self._human_user(author_id)
            message.author = author
            message.member = self._make_member(author)
        payload = message.to_json()
        self._broadcast_dispatch("MESSAGE_UPDATE", payload)
        return payload

    def inject_delete(self, channel_id: str, message_id: str) -> None:
        """Remove one stored message and dispatch its MESSAGE_DELETE."""
        if message_id not in self._messages.get(channel_id, {}):
            raise ValueError(f"unknown message {message_id!r}")
        del self._messages[channel_id][message_id]
        self._reactions.pop((channel_id, message_id), None)
        self._broadcast_dispatch(
            "MESSAGE_DELETE",
            {
                "id": message_id,
                "channel_id": channel_id,
                "guild_id": self._guild_id,
            },
        )

    def inject_dispatch(self, t: str, d: Any) -> None:
        """Raw dispatch passthrough for scenario-specific events."""
        self._broadcast_dispatch(t, d)

    # -- world management ---------------------------------------------------

    def add_channel(self, channel_id: str, name: str = "lab-channel") -> Channel:
        channel = Channel(str(channel_id), name, self._guild_id)
        self._channels[channel.id] = channel
        return channel

    def messages(self, channel_id: str | None = None) -> dict[str, list[dict[str, Any]]]:
        snapshot: dict[str, list[dict[str, Any]]] = {}
        for cid, messages in self._messages.items():
            if channel_id is not None and cid != channel_id:
                continue
            snapshot[cid] = [m.to_json() for m in messages.values()]
        return snapshot

    def reactions(self) -> dict[str, Any]:
        return {
            f"{cid}/{mid}": {emoji: sorted(users) for emoji, users in reactions.items()}
            for (cid, mid), reactions in self._reactions.items()
        }

    def state(self) -> dict[str, Any]:
        return {
            "ready": self._started,
            "gateway_connected": self.connected,
            "sessions": sorted(self._sessions),
            "channels": sorted(self._channels),
            "message_count": sum(len(m) for m in self._messages.values()),
            "faults": [self._fault_json(f) for f in self._faults],
            "log_length": len(self._log),
            "log_dropped": self._log_dropped,
            "gateway_url": self.gateway_url,
            "rest_url": self.rest_url,
        }

    def reset(self) -> None:
        self._messages.clear()
        self._reactions.clear()
        self._nonces.clear()
        self._faults.clear()
        self._log.clear()

    # -- control API --------------------------------------------------------

    async def _handle_control(self, request: HttpRequest) -> HttpResponse:
        parts = [p for p in request.path.split("/") if p]
        if not parts or parts[0] != "control":
            return _json_response(404, {"error": "unknown control route"})
        route = parts[1:]
        try:
            if request.method == "GET" and route == ["state"]:
                return _json_response(200, self.state())
            if request.method == "GET" and route == ["log"]:
                query = request.query
                entries = self.log_entries(
                    kind=query.get("kind"),
                    event=query.get("type"),
                    method=query.get("method"),
                    path_glob=query.get("path"),
                    route=query.get("route"),
                    since=int(query["since"]) if "since" in query else None,
                    limit=int(query["limit"]) if "limit" in query else None,
                )
                return _json_response(
                    200, {"entries": entries, "log_dropped": self._log_dropped}
                )
            if request.method == "POST" and route == ["log", "clear"]:
                self.clear_log()
                return _json_response(200, {"cleared": True})
            if (request.method == "DELETE" and route == ["faults"]) or (
                request.method == "POST" and route == ["faults", "clear"]
            ):
                self.clear_faults()
                return _json_response(200, {"cleared": True})
            if request.method == "POST" and route == ["faults"]:
                body = self._control_body(request)
                fault_id = self.script_fault(
                    body["method"],
                    body["path"],
                    status=int(body.get("status", 429)),
                    retry_after=float(body.get("retry_after", 1.0)),
                    message=body.get("message"),
                    code=body.get("code"),
                    delay_ms=int(body.get("delay_ms", 0)),
                    times=int(body.get("times", 1)),
                )
                return _json_response(200, {"id": fault_id})
            if request.method == "POST" and route == ["channels"]:
                body = self._control_body(request)
                channel = self.add_channel(str(body["id"]), body.get("name", "lab-channel"))
                return _json_response(200, channel.to_json())
            if request.method == "POST" and route == ["messages"]:
                body = self._control_body(request)
                message = self.inject_message(
                    body.get("channel_id", DEFAULT_CHANNEL_ID),
                    body.get("content", "hello from the lab"),
                    author_id=body.get("author_id"),
                    reply_to=body.get("reply_to"),
                )
                return _json_response(200, message)
            if request.method == "POST" and route == ["typing"]:
                body = self._control_body(request)
                self.inject_typing(body.get("channel_id", DEFAULT_CHANNEL_ID), body.get("user_id"))
                return _json_response(200, {"dispatched": "TYPING_START"})
            if request.method == "POST" and route == ["reactions"]:
                body = self._control_body(request)
                emoji = body.get("emoji") or {}
                self.inject_reaction(
                    body["channel_id"],
                    body["message_id"],
                    emoji_name=emoji.get("name", "\U0001f680"),
                    emoji_id=emoji.get("id"),
                    user_id=body.get("user_id"),
                    action=body.get("action", "add"),
                    burst=bool(body.get("burst", False)),
                )
                return _json_response(200, {"dispatched": "MESSAGE_REACTION_" + body.get("action", "add").upper()})
            if request.method == "POST" and route == ["edit"]:
                body = self._control_body(request)
                payload = self.inject_edit(
                    body["channel_id"],
                    body["message_id"],
                    body.get("content", ""),
                    author_id=body.get("author_id"),
                )
                return _json_response(200, payload)
            if request.method == "POST" and route == ["delete"]:
                body = self._control_body(request)
                self.inject_delete(body["channel_id"], body["message_id"])
                return _json_response(200, {"dispatched": "MESSAGE_DELETE"})
            if request.method == "POST" and route == ["dispatch"]:
                body = self._control_body(request)
                self.inject_dispatch(body["t"], body.get("d"))
                return _json_response(200, {"dispatched": body["t"]})
            if request.method == "POST" and route == ["gateway", "close"]:
                await self.close_gateway()
                return _json_response(200, {"closed": True})
            if request.method == "POST" and route == ["reset"]:
                self.reset()
                return _json_response(200, {"reset": True})
        except (KeyError, ValueError) as exc:
            return _json_response(400, {"error": str(exc)})
        return _json_response(404, {"error": "unknown control route"})

    @staticmethod
    def _control_body(request: HttpRequest) -> dict[str, Any]:
        if not request.body:
            return {}
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("control body must be a JSON object")
        return body

    @staticmethod
    def _fault_json(fault: Fault) -> dict[str, Any]:
        return {
            "id": fault.id,
            "method": fault.method,
            "path": fault.path_pattern,
            "status": fault.status,
            "retry_after": fault.retry_after,
            "delay_ms": fault.delay_ms,
            "times": fault.times,
            "hits": fault.hits,
        }


_PENDING_SENDS: set[asyncio.Future[None]] = set()


# --------------------------------------------------------------------------
# Standalone entry point
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake Discord service for the MEDRE lab")
    parser.add_argument("--host", default="127.0.0.1", help="bind host (container: 0.0.0.0)")
    parser.add_argument("--rest-port", type=int, default=REST_DEFAULT_PORT)
    parser.add_argument("--gateway-port", type=int, default=GATEWAY_DEFAULT_PORT)
    parser.add_argument("--control-port", type=int, default=CONTROL_DEFAULT_PORT)
    parser.add_argument(
        "--advertise-gateway",
        default=None,
        help="hostname advertised in /gateway/bot (default: bind host); set to the fake's service name in compose",
    )
    parser.add_argument("--heartbeat-interval-ms", type=int, default=30_000)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    fake = FakeDiscord(
        host=args.host,
        rest_port=args.rest_port,
        gateway_port=args.gateway_port,
        control_port=args.control_port,
        advertise_gateway_host=args.advertise_gateway,
        heartbeat_interval_ms=args.heartbeat_interval_ms,
    )

    async def run() -> None:
        loop = asyncio.get_running_loop()
        stopping = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stopping.set)
            except NotImplementedError:
                pass
        await fake.start()
        print(
            f"fake discord: rest {fake.rest_url} gateway {fake.gateway_url} control {fake.control_url}",
            flush=True,
        )
        await stopping.wait()
        await fake.close()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
