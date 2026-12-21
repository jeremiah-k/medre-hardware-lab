"""Loopback provider fixtures for installed-wheel Matrix qualification."""

import asyncio
import json
import os
import ssl
import sys
import zlib
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from media_contract import (
    discord_attachment_payload,
    discord_multipart_upload,
    telegram_document_payload,
    telegram_get_file_result,
    telegram_send_document_upload,
)
from telegram_contract import telegram_subscription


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
async def telegram_boundary(adapter_version):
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
    # The media arms: registered Bot API files, their download observations,
    # and the recorded sendDocument uploads. The download route models the
    # short-lived file_path URL the server's file_url template resolves.
    file_meta = {}
    files = {}
    get_file_calls = []
    file_fetches = []
    documents = []

    def message(addr, msg_id, text=None, *, automated=False, document=None):
        chat, topic = addr.split("/")
        payload = {
            "chat": {"id": int(chat), "type": "supergroup"},
            "message_id": msg_id,
            "from": {
                "id": bot_id if automated else 7,
                "is_bot": automated,
                "first_name": "Fixture",
            },
            "date": int(datetime.now(UTC).timestamp()),
            "is_topic_message": True,
            "message_thread_id": int(topic),
        }
        if text is not None:
            payload["text"] = text
        if document is not None:
            payload["document"] = document
        return payload

    async def ingress(addr, msg_id, text):
        update_id = 201 + len(queued)
        queued.append({"update_id": update_id, "message": message(addr, msg_id, text)})
        changed.set()

    async def ingress_file(
        addr, msg_id, *, filename, content_type, data, declared_size=None
    ):
        size = declared_size if declared_size is not None else len(data)
        file_id = f"loop-file-{msg_id}"
        file_path = f"documents/{msg_id}/{filename}"
        file_meta[file_id] = {
            "file_id": file_id,
            "file_unique_id": f"loop-unique-{msg_id}",
            "file_size": size,
            "file_path": file_path,
        }
        files[file_path] = data
        update_id = 201 + len(queued)
        queued.append(
            {
                "update_id": update_id,
                "message": message(
                    addr,
                    msg_id,
                    document=telegram_document_payload(
                        file_id=file_id,
                        file_unique_id=f"loop-unique-{msg_id}",
                        file_size=size,
                        filename=filename,
                        content_type=content_type,
                    ),
                ),
            }
        )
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
            subscription = telegram_subscription(
                form["allowed_updates"], adapter_version
            )
            assert subscription is not None, (
                f"declared subscription {form['allowed_updates']!r} violates "
                f"the {adapter_version} wire contract"
            )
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
        elif method == "getfile":
            file_id = form["file_id"]
            get_file_calls.append(file_id)
            meta = file_meta.get(file_id)
            if meta is None:
                raise web.HTTPNotFound()
            result = telegram_get_file_result(**meta)
        elif method == "sendmessage":
            assert f'{form["chat_id"]}/{form["message_thread_id"]}' == address
            assert json.loads(form["link_preview_options"]) == {"is_disabled": True}
            sent.append(form["text"])
            result = message(address, 9900 + len(sent), form["text"], automated=True)
        elif method == "senddocument":
            upload = telegram_send_document_upload(form)
            assert f"{upload.chat_id}/{upload.thread_id}" == address
            documents.append(upload)
            result = message(
                address,
                9920 + len(documents),
                automated=True,
                document=telegram_document_payload(
                    file_id=f"loop-out-{len(documents)}",
                    file_unique_id=f"loop-out-unique-{len(documents)}",
                    file_size=len(upload.data),
                    filename=upload.filename,
                    content_type=upload.content_type,
                ),
            )
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True, "result": result})

    async def file_endpoint(request):
        if request.match_info["token"] != token:
            raise web.HTTPUnauthorized()
        path = request.match_info["path"]
        data = files.get(path)
        if data is None:
            raise web.HTTPNotFound()
        file_fetches.append(path)
        return web.Response(body=data, content_type="application/octet-stream")

    server = web.Application()
    server.router.add_post("/bot{token}/{method}", endpoint)
    server.router.add_get("/file/bot{token}/{path:.+}", file_endpoint)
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
                ingress_file=ingress_file,
                acknowledged=acknowledged,
                outbound_id="9901",
                documents=documents,
                file_fetches=file_fetches,
                get_file_calls=get_file_calls,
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
    # The media arms: one CDN-mock download source per gateway attachment,
    # the fetches it served, and the multipart uploads the adapter sent.
    cdn_served = {}
    cdn_fetches = []
    upload_attempts = []
    uploads = []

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

    def message(addr, msg_id, text, *, automated=False, attachments=()):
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
            "attachments": list(attachments),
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
        if request.content_type.startswith("multipart/"):
            return await send_attachment(request)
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

    async def send_attachment(request):
        form = await request.post()
        upload = discord_multipart_upload(form)
        upload_attempts.append(upload)
        if len(upload_attempts) == 1:
            return web.json_response({"message": "Retry fixture"}, status=503)
        assert upload_attempts[0] == upload
        uploads.append(upload)
        return web.json_response(
            message(address, 9920 + len(uploads), upload.content, automated=True)
        )

    async def cdn_media(request):
        path = request.match_info["path"]
        data = cdn_served.get(path)
        if data is None:
            raise web.HTTPNotFound()
        cdn_fetches.append(path)
        return web.Response(body=data, content_type="application/octet-stream")

    async def ingress_file(
        addr, msg_id, *, filename, content_type, data, declared_size=None
    ):
        assert len(sockets) == 1
        dispatch = next(iter(sockets.values()))
        attachment_id = f"7700{msg_id}"
        path = f"{attachment_id}/{filename}"
        cdn_served[path] = data
        url = f"{cdn_base['url']}/cdn/{path}"
        payload = discord_attachment_payload(
            attachment_id=attachment_id,
            filename=filename,
            content_type=content_type,
            size=declared_size if declared_size is not None else len(data),
            url=url,
        )
        await dispatch(
            "MESSAGE_CREATE", message(addr, msg_id, "", attachments=[payload])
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
    server.router.add_get("/cdn/{path:.+}", cdn_media)
    server.router.add_get("/gateway", websocket)
    gateway_bot = hikari.GatewayBot
    cdn_base = {}
    async with serve(server) as base:
        cdn_base["url"] = base

        def bot_factory(token, **kwargs):
            return gateway_bot(token, rest_url=base, **kwargs)

        with patch("hikari.GatewayBot", bot_factory):
            yield SimpleNamespace(
                token=token,
                address=address,
                outside="123456789112345679",
                send=sent,
                ingress=ingress,
                ingress_file=ingress_file,
                acknowledged=None,
                outbound_id="9910",
                uploads=uploads,
                cdn_fetches=cdn_fetches,
            )


# ergo pins nickname == account name (strict reservation), so the
# account the fixture registers carries the same long shape the route
# is configured with; the long nick/user stress the relay prefix in
# the ceiling measurement.
IRC_BRIDGE_NICKNAME = "medre_bridge_qual_long"
IRC_HUMAN_NICKNAME = "medre_human"
IRC_CHANNEL = "#medre"
IRC_OUTSIDE_CHANNEL = "#outside"

# What the counterpart itself negotiates. The candidate adapter negotiates
# its own capability set; the counterpart only needs message-tags so the
# server-assigned msgid of bridged lines is visible for the receipt check.
IRC_COUNTERPART_CAPABILITIES = {"message-tags"}


def _redact_lab_line(data, encoding):
    """Mask NickServ credential payloads before a line reaches the log.

    The lab's counterpart clients keep pydle's stock wire renderer, which
    logs every outgoing line verbatim; the provisioning REGISTER and any
    IDENTIFY carry the disposable account passwords.
    """
    text = data.decode(encoding, "replace") if isinstance(data, bytes) else str(data)
    head = text.split(" ", 2)
    if head and head[0] == "OPER":
        return "OPER [redacted]"
    if len(head) >= 3 and head[0] == "PRIVMSG" and head[1].casefold() == "nickserv":
        command = head[2].lstrip(":").split(" ", 1)
        if command and command[0].upper() in ("REGISTER", "IDENTIFY"):
            return "PRIVMSG NickServ :REGISTER [redacted]"
    return text


@asynccontextmanager
async def irc_boundary(*, host, port, oper_name, oper_password, bridge_password=None):
    """The IRC side of the qualification: real ergo server, real pydle.

    Unlike the Telegram and Discord fixtures, nothing is faked here: the
    campaign runs a disposable ergo container (see qualify.sh), and this
    fixture provisions two accounts on it (NickServ REGISTER, SASL PLAIN),
    keeps a human counterpart connected for ingress and observation, and
    exposes the bridge's SASL password as ``token`` for the route
    environment and the credential scan.
    """
    import pydle

    class _QuietQuitClient(pydle.Client):
        """A raw campaign client that leaves the server without a scene.

        pydle auto-reconnects on an unexpected disconnect and its read
        loop lets a server-initiated TLS teardown (the counterpart of the
        client's own QUIT) escape as an unretrieved task exception; under
        a DEBUG campaign log those render as rig-made ERROR lines that
        invite misreads of the evidence. The adapter's own client carries
        the same two guards (RECONNECT_ON_ERROR and a tracked read loop).
        """

        RECONNECT_ON_ERROR = False

        def _reset_attributes(self):
            super()._reset_attributes()
            # pydle resets attributes in the middle of _disconnect, BEFORE
            # on_disconnect fires; the bookkeeping containers must survive
            # that reset or the dispatcher tasks spawned before it are
            # orphaned and surface as destroyed-pending in the campaign
            # log.
            if getattr(self, "done", None) is None:
                self.done = asyncio.Event()
            if getattr(self, "_read_task", None) is None:
                self._read_task = None
            if getattr(self, "_raw_tasks", None) is None:
                self._raw_tasks = set()

        async def on_disconnect(self, expected):
            self.done.set()

        async def on_raw(self, message):
            # pydle dispatches every inbound line as its own task
            # (client.py:414); track them so a quit can reap them instead
            # of leaking "task destroyed but it is pending" into the log.
            task = asyncio.current_task()
            self._raw_tasks.add(task)
            try:
                await super().on_raw(message)
            finally:
                self._raw_tasks.discard(task)

        async def handle_forever(self):
            self._read_task = asyncio.current_task()
            try:
                await super().handle_forever()
            except (ssl.SSLError, ConnectionError, OSError):
                # The server answered our QUIT by closing the TLS session.
                pass

        async def wait_quit_done(self, timeout=30):
            """Reap the client after its own QUIT.

            The read loop finishes first (it is what spawns the dispatcher
            tasks); whatever dispatcher task is still parked on pydle's
            internal WHOIS bookkeeping futures after that cannot complete
            once the connection is gone, so it is cancelled instead of
            leaked as a destroyed-pending task in the campaign log.
            """
            await asyncio.wait_for(self.done.wait(), timeout=timeout)
            if self._read_task is not None:
                try:
                    await asyncio.wait_for(self._read_task, timeout=timeout)
                except (ssl.SSLError, ConnectionError, OSError, asyncio.TimeoutError):
                    pass
            for task in list(self._raw_tasks):
                if not task.done():
                    task.cancel()

    observed = []
    notices = []
    noticed = asyncio.Event()

    class Counterpart(_QuietQuitClient):
        """See the module docstring of the campaign runner for the LS note."""

        def __init__(self, nickname, password=None):
            self._ready = asyncio.Event()
            self._ls_parts = []
            super().__init__(
                nickname,
                sasl_username=nickname if password else None,
                sasl_password=password,
                sasl_mechanism="PLAIN" if password else None,
            )

        async def _send(self, data):
            """pydle's _send with the credential payload masked in the log.

            The campaign runs with a DEBUG wire log; pydle renders every
            outgoing line verbatim, and the provisioning REGISTER carries
            the disposable account password. The stock body is replicated
            WITHOUT its verbatim debug line, never delegated to.
            """
            if not isinstance(data, (bytes, str)):
                data = str(data)
            self.logger.debug(
                ">> %s",
                _redact_lab_line(data, getattr(self, "encoding", "utf-8")),
            )
            try:
                await self.connection.send(
                    data.encode(self.encoding) if isinstance(data, str) else data
                )
            except asyncio.TimeoutError:
                self.logger.error(
                    "send() timed out - connection appears dead, disconnecting"
                )
                await self.disconnect(expected=False)
                raise

        async def on_raw_cap_ls(self, params):
            if len(params) == 2 and params[0] == "*":
                self._ls_parts.append(params[1])
                return
            parts = self._ls_parts
            self._ls_parts = []
            parts.append(params[0] if len(params) == 1 else params[1])
            to_request = [
                token.partition("=")[0]
                for token in " ".join(parts).split()
                if token.partition("=")[0] in IRC_COUNTERPART_CAPABILITIES
            ]
            self._capabilities_requested.update(to_request)
            if to_request:
                await self.rawmsg("CAP", "REQ", " ".join(to_request))
            else:
                await self.rawmsg("CAP", "END")

        async def on_capability_message_tags_available(self, value):
            return True

        async def on_capability_account_notify_available(self, value):
            return False

        async def on_capability_away_notify_available(self, value):
            return False

        async def on_capability_extended_join_available(self, value):
            return False

        async def on_capability_multi_prefix_available(self, value):
            return False

        async def on_capability_tls_available(self, value):
            return False

        async def on_capability_account_tag_available(self, value):
            return False

        async def on_capability_cap_notify_available(self, value):
            return True

        async def on_capability_chghost_available(self, value):
            return False

        async def on_capability_echo_message_available(self, value):
            return False

        async def on_capability_invite_notify_available(self, value):
            return False

        async def on_capability_userhost_in_names_available(self, value):
            return False

        async def on_capability_monitor_notify_available(self, value):
            return False

        async def on_capability_server_time_available(self, value):
            return False

        async def on_notice(self, target, by, message):
            notices.append(message)
            noticed.set()
            await super().on_notice(target, by, message)

        async def on_connect(self):
            self._ready.set()
            await super().on_connect()

        async def on_raw(self, message):
            await super().on_raw(message)
            if str(message.command) == "PRIVMSG":
                source = getattr(message, "source", "") or ""
                nick = source.split("!", 1)[0]
                if nick.casefold() != self.nickname.casefold():
                    tags = dict(getattr(message, "tags", None) or {})
                    observed.append(
                        {"text": message.params[-1], "msgid": tags.get("msgid")}
                    )
            if str(message.command) == "QUIT":
                source = getattr(message, "source", "") or ""
                if source.split("!", 1)[0].casefold() == IRC_BRIDGE_NICKNAME.casefold():
                    bridge_quit.set()
            if str(message.command) == "JOIN":
                source = getattr(message, "source", "") or ""
                if source.split("!", 1)[0].casefold() == IRC_BRIDGE_NICKNAME.casefold():
                    bridge_joined.set()

    replies = []

    class Provisioner(_QuietQuitClient):
        def __init__(self, nickname, password):
            self._password = password
            self._ready = asyncio.Event()
            super().__init__(nickname)

        async def on_raw(self, message):
            replies.append(str(message.command))
            await super().on_raw(message)

        async def wait_done(self, timeout=30):
            await self.wait_quit_done(timeout=timeout)

        async def _send(self, data):
            """pydle's _send with the credential payload masked in the log."""
            if not isinstance(data, (bytes, str)):
                data = str(data)
            self.logger.debug(
                ">> %s",
                _redact_lab_line(data, getattr(self, "encoding", "utf-8")),
            )
            try:
                await self.connection.send(
                    data.encode(self.encoding) if isinstance(data, str) else data
                )
            except asyncio.TimeoutError:
                self.logger.error(
                    "send() timed out - connection appears dead, disconnecting"
                )
                await self.disconnect(expected=False)
                raise

        async def on_notice(self, target, by, message):
            notices.append(message)
            noticed.set()
            await super().on_notice(target, by, message)

        async def on_connect(self):
            self._ready.set()
            await super().on_connect()

    async def register_account(client, password):
        await client._ready.wait()
        notices.clear()
        await client.rawmsg("PRIVMSG", "NickServ", f"REGISTER {password}")
        async with asyncio.timeout(15):
            while not any("account" in line.lower() for line in notices):
                noticed.clear()
                await noticed.wait()

    async def connect_counterpart(nickname, password):
        client = Counterpart(nickname, password)
        await client.connect(host, port, tls=True, tls_verify=True)
        return client

    # The campaign script mints this before bring-up so the exit-path
    # credential scan holds the exact wire secret; the mint here is the
    # fallback for direct fixture use.
    bridge_password = bridge_password or f"bridge-{b64encode(os.urandom(18)).decode()}"
    human_password = f"human-{b64encode(os.urandom(18)).decode()}"
    bridge_quit = asyncio.Event()
    bridge_joined = asyncio.Event()

    bridge = Provisioner(IRC_BRIDGE_NICKNAME, bridge_password)
    await bridge.connect(host, port, tls=True, tls_verify=True)
    await register_account(bridge, bridge_password)
    await bridge.quit("provisioned")

    human = await connect_counterpart(IRC_HUMAN_NICKNAME, human_password)
    await register_account(human, human_password)
    await human.join(IRC_CHANNEL)
    await human.join(IRC_OUTSIDE_CHANNEL)

    class IrcFixture:
        resend_duplicate = False
        acknowledged = None
        server_host = host
        server_port = port
        nickname = IRC_BRIDGE_NICKNAME

        @property
        def token(self):
            return bridge_password

        @property
        def address(self):
            return IRC_CHANNEL

        @property
        def outside(self):
            return IRC_OUTSIDE_CHANNEL

        @property
        def send(self):
            return [entry["text"] for entry in observed]

        @property
        def observed(self):
            return observed

        @property
        def outbound_id(self):
            for entry in observed:
                if entry["msgid"]:
                    return entry["msgid"]
            raise AssertionError("the counterpart never saw a bridged line")

        async def ingress(self, addr, msg_id, text):
            await human.rawmsg("PRIVMSG", addr, text)

        async def reconnect(self):
            """Kill the bridge's connection; the route must reconnect.

            An oper KILL severs exactly the bridge's TCP session and leaves
            the server, its port binding and the counterpart untouched —
            restarting the container cannot be used because Docker rebinds
            the ephemeral host port, which the adapter would never find
            again.
            """
            admin = Provisioner(f"reconnect_{os.urandom(2).hex()}", "")
            await admin.connect(host, port, tls=True, tls_verify=True)
            try:
                await admin._ready.wait()
                await admin.rawmsg("OPER", oper_name, oper_password)
                async with asyncio.timeout(15):
                    while "381" not in replies:
                        replies.clear()
                        await asyncio.sleep(0.1)
                bridge_quit.clear()
                bridge_joined.clear()
                await admin.rawmsg(
                    "KILL", IRC_BRIDGE_NICKNAME, "qualification reconnect"
                )
                async with asyncio.timeout(15):
                    await bridge_quit.wait()
                # Never send into a channel the bridge has not rejoined:
                # IRC has no history, so an earlier line would be lost.
                async with asyncio.timeout(30):
                    await bridge_joined.wait()
            finally:
                await admin.quit("reconnect done")
                await admin.wait_done()

    try:
        yield IrcFixture()
    finally:
        for client in (human, bridge):
            try:
                await client.disconnect(expected=False)
            except Exception:
                pass
            await client.wait_quit_done()
