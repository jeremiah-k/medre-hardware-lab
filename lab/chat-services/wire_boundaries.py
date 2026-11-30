"""Loopback provider fixtures for installed-wheel Matrix qualification."""

import asyncio
import json
import sys
import zlib
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web


@asynccontextmanager
async def serve(app):
    server = web.AppRunner(app, shutdown_timeout=1, access_log=None)
    await server.setup()
    try:
        await web.TCPSite(server, "127.0.0.1", 0).start()
        yield f"http://127.0.0.1:{server.addresses[0][1]}"
    finally:
        await server.cleanup()


@asynccontextmanager
async def telegram_boundary():
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer

    bot_id = 99
    token = f"{bot_id}:loopback-qualification-dummy"
    address = "-1001234567890/42"
    queued = []
    acknowledged = []
    sent = []
    changed = asyncio.Event()

    def message(addr, msg_id, text, *, automated=False):
        chat, topic = addr.split("/")
        return {
            "chat": {"id": int(chat), "type": "supergroup"},
            "message_id": msg_id,
            "from": {
                "id": bot_id if automated else 7,
                "is_bot": automated,
                "first_name": "Fixture",
            },
            "date": int(datetime.now(UTC).timestamp()),
            "text": text,
            "is_topic_message": True,
            "message_thread_id": int(topic),
        }

    async def ingress(addr, msg_id, text):
        update_id = 201 + len(queued)
        queued.append({"update_id": update_id, "message": message(addr, msg_id, text)})
        changed.set()

    async def endpoint(request):
        if request.match_info["token"] != token:
            raise web.HTTPUnauthorized()
        method = request.match_info["method"].lower()
        form = await request.post()
        if method == "getme":
            result = {
                "id": bot_id,
                "is_bot": True,
                "first_name": "Fixture",
                "can_join_groups": True,
                "can_read_all_group_messages": True,
                **dict.fromkeys(
                    (
                        "supports_guest_queries",
                        "supports_inline_queries",
                        "needs_inline_query_location",
                        "can_connect_to_business",
                        "has_main_web_app",
                        "has_topics_enabled",
                        "allows_users_to_create_topics",
                        "has_topic_sidebar",
                        "can_manage_bots",
                        "supports_join_request_queries",
                    ),
                    False,
                ),
            }
        elif method == "getwebhookinfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 0,
            }
        elif method == "getupdates":
            assert json.loads(form["allowed_updates"]) == ["message"]
            if "offset" in form:
                acknowledged.extend(
                    record["update_id"]
                    for record in queued
                    if record["update_id"] < int(form["offset"])
                    and record["update_id"] not in acknowledged
                )
            result = [
                record for record in queued if record["update_id"] not in acknowledged
            ]
            if not result and form["timeout"] != "1":
                changed.clear()
                try:
                    async with asyncio.timeout(2):
                        await changed.wait()
                except TimeoutError:
                    pass
                result = [
                    record
                    for record in queued
                    if record["update_id"] not in acknowledged
                ]
        elif method == "sendmessage":
            assert f'{form["chat_id"]}/{form["message_thread_id"]}' == address
            assert json.loads(form["link_preview_options"]) == {"is_disabled": True}
            sent.append(form["text"])
            result = message(address, 9900 + len(sent), form["text"], automated=True)
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    async with serve(server) as base:
        api = TelegramAPIServer.from_base(base)

        def bot_factory(token):
            return Bot(token, session=AiohttpSession(api=api))

        with patch("medre.adapters.telegram.session.Bot", bot_factory):
            yield SimpleNamespace(
                token=token,
                address=address,
                outside="-1001234567890/43",
                send=sent,
                ingress=ingress,
                acknowledged=acknowledged,
                outbound_id="9901",
            )


@asynccontextmanager
async def discord_boundary():
    import hikari

    bot_id = "123456789012345678"
    token = f"{b64encode(bot_id.encode()).decode()}.qualification.fixture"
    address = "123456789112345678"
    sockets = {}
    sent = []
    attempts = []

    def user(user_id, *, automated=False):
        return {
            "id": user_id,
            "username": "fixture",
            "discriminator": "0",
            "avatar": None,
            "bot": automated,
            "mfa_enabled": False,
            "flags": 0,
        }

    def message(addr, msg_id, text, *, automated=False):
        return {
            "id": str(msg_id),
            "channel_id": addr,
            "guild_id": "4",
            "author": user(bot_id if automated else "7", automated=automated),
            "content": text,
            "timestamp": datetime.now(UTC).isoformat(),
            "edited_timestamp": None,
            "tts": False,
            "pinned": False,
            "type": 0,
            "flags": 0,
            "attachments": [],
            "embeds": [],
            "mention_everyone": False,
        }

    async def get_gateway(request):
        assert request.headers["Authorization"] == f"Bot {token}"
        return web.json_response(
            {
                "url": f"ws://{request.host}/gateway",
                "shards": 1,
                "session_start_limit": {
                    "total": 10,
                    "remaining": 10,
                    "reset_after": 1000,
                    "max_concurrency": 1,
                },
            }
        )

    async def get_channel(request):
        assert request.match_info["channel"] == address
        return web.json_response(
            {
                "id": address,
                "type": 0,
                "guild_id": "4",
                "name": "fixture",
                "permission_overwrites": [],
                "topic": None,
                "position": 0,
            }
        )

    async def send_message(request):
        assert request.match_info["channel"] == address
        assert request.headers["Authorization"] == f"Bot {token}"
        body = await request.json()
        assert body["allowed_mentions"] == {"parse": []}
        assert body["enforce_nonce"] is True and body["nonce"]
        attempts.append(body)
        if len(attempts) == 1:
            return web.json_response({"message": "Retry fixture"}, status=503)
        assert attempts[0] == body
        sent.append(body["content"])
        return web.json_response(
            message(address, 9910, body["content"], automated=True)
        )

    async def websocket(request):
        compression = request.query["compress"]
        if compression == "zlib-stream":
            zlib_encoder = zlib.compressobj()

            def encode(data):
                return zlib_encoder.compress(data) + zlib_encoder.flush(
                    zlib.Z_SYNC_FLUSH
                )

        elif compression == "zstd-stream":
            module = (
                "compression.zstd" if sys.version_info >= (3, 14) else "backports.zstd"
            )
            compressor = import_module(module).ZstdCompressor()

            def encode(data):
                return compressor.compress(data, compressor.FLUSH_BLOCK)

        else:
            raise web.HTTPBadRequest(text="unsupported fixture compression")

        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sequence = 0

        async def push(payload):
            await ws.send_bytes(encode(json.dumps(payload).encode()))

        async def dispatch(event, data):
            nonlocal sequence
            sequence += 1
            await push({"op": 0, "t": event, "s": sequence, "d": data})

        await push({"op": 10, "d": {"heartbeat_interval": 30_000}})
        try:
            async for frame in ws:
                data = json.loads(frame.data)
                if data["op"] == 1:
                    await push({"op": 11, "d": None})
                elif data["op"] == 2:
                    assert data["d"]["token"] == token
                    sockets[ws] = dispatch
                    await dispatch(
                        "READY",
                        {
                            "v": 10,
                            "resume_gateway_url": f"ws://{request.host}/gateway",
                            "session_id": "fixture-session",
                            "user": user(bot_id, automated=True),
                            "guilds": [],
                            "application": {"id": bot_id, "flags": 0},
                        },
                    )
        finally:
            sockets.pop(ws, None)
        return ws

    async def ingress(addr, msg_id, text):
        assert len(sockets) == 1
        dispatch = next(iter(sockets.values()))
        await dispatch("MESSAGE_CREATE", message(addr, msg_id, text))

    server = web.Application()
    server.router.add_get("/gateway/bot", get_gateway)
    server.router.add_get("/channels/{channel}", get_channel)
    server.router.add_post("/channels/{channel}/messages", send_message)
    server.router.add_get("/gateway", websocket)
    gateway_bot = hikari.GatewayBot
    async with serve(server) as base:

        def bot_factory(token, **kwargs):
            return gateway_bot(token, rest_url=base, **kwargs)

        with patch("hikari.GatewayBot", bot_factory):
            yield SimpleNamespace(
                token=token,
                address=address,
                outside="123456789112345679",
                send=sent,
                ingress=ingress,
                acknowledged=None,
                outbound_id="9910",
            )
