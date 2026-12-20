"""At-head TELEGRAM adapter probe: drives the pinned adapter at its held
head against the fake Bot API (telegram-fake) inside the one-shot probe
container. The probe only DRIVES; every scenario assertion reads the fake's
recorded control log on the host (lab/fake_assert.py).

Launch-time wiring (the instance contract's recorded pairing, NOT an
adapter change): aiogram's session is pointed at the fake via
TelegramAPIServer.from_base — lab/config/medre-adapter-telegram.yaml and
tests/test_lab_fake_telegram.py prove the same line. Every other line of
the held-head adapter runs unchanged.

Usage:
    python3 telegram_probe.py ACTION [options]

    ACTION: typing | reaction | edit | degraded-reply | flood-429 |
            send-timeout

Options:
    --base URL    fake Bot API base (default http://telegram-fake:18080)
    --token STR   the fake's built-in default token
    --chat STR    plain chat address (e.g. -1001234567890)
    --address STR topic address (e.g. -1001234567890/42)

The probe prints progress lines and finishes with `ATHEAD-OK {json}` on
success (the facts the scenario's log assertions need); any failure exits
nonzero with the error on stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from unittest.mock import AsyncMock

ADAPTER_ID = "telegram_bridge"
EDIT_MESSAGE_ID = 77
EDIT_TEXT = "edited body"
REPLY_TARGET = 444
REPLY_FALLBACK = "orig quote"
REPLY_BODY = "relay body"
FLOOD_RETRY_AFTER = 3
HOLD_BODY = "held body"


def control(base: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        base + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"} if body else {},
        method="POST" if body is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"control {path} -> HTTP {error.code}: {error.read().decode()}") from None


async def drive(args: argparse.Namespace) -> dict:
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer

    import medre.adapters.telegram.session as session_module
    from medre.adapters.telegram.adapter import TelegramAdapter
    from medre.adapters.telegram.config import TelegramConfig
    from medre.core.contracts import AdapterContext
    from medre.core.contracts.typing import TypingTarget, TypingUpdate
    from medre.core.ingress.types import AdmissionResult
    from medre.core.rendering.renderer import RenderingResult

    # The contract's launch-time library configuration: the adapter's own
    # `Bot(token)` resolves through the fake this probe names.
    api = TelegramAPIServer.from_base(args.base)
    session_module.Bot = lambda token: Bot(token, session=AiohttpSession(api=api))

    admitted: list = []
    edit_admitted = asyncio.Event()

    async def admit(event, provenance, *, attachment=None):
        admitted.append(event)
        edit_admitted.set()
        return AdmissionResult(event.event_id, True, provenance, "pending")

    context = AdapterContext(
        adapter_id=ADAPTER_ID,
        publish_inbound=AsyncMock(),
        logger=logging.getLogger("athead-telegram"),
        clock=lambda: datetime.now(UTC),
        shutdown_event=asyncio.Event(),
        admit_inbound=admit,
    )
    adapter = TelegramAdapter(
        TelegramConfig(ADAPTER_ID, (args.address, args.chat), args.token)
    )
    await adapter.start(context)
    facts: dict = {}
    try:
        if args.action == "typing":
            await adapter.send_typing(
                TypingUpdate(
                    target=TypingTarget(ADAPTER_ID, args.address), timeout_seconds=5.0
                )
            )
        elif args.action == "reaction":
            await adapter.deliver(
                RenderingResult(
                    "athead-reaction",
                    ADAPTER_ID,
                    args.chat,
                    {"reaction_native_ref": "555", "reaction_emoji": "👍"},
                )
            )
            facts["reaction_target"] = "555"
        elif args.action == "edit":
            response = control(
                args.base,
                "/__control/updates",
                {
                    "build": {
                        "kind": "edited_message",
                        "topic": int(args.topic),
                        "message_id": EDIT_MESSAGE_ID,
                        "text": EDIT_TEXT,
                    }
                },
            )
            facts["update_id"] = response["result"]["update_ids"][0]
            # The durable admission boundary; the SCENARIO's wire proof is the
            # confirming getUpdates offset, asserted host-side from the log.
            await asyncio.wait_for(edit_admitted.wait(), 15)
        elif args.action == "degraded-reply":
            control(
                args.base,
                "/__control/script",
                {
                    "method": "sendMessage",
                    "responses": [
                        {
                            "fault": "bad_request",
                            "description": "Bad Request: message to be replied not found",
                        }
                    ],
                },
            )
            await adapter.deliver(
                RenderingResult(
                    "athead-degraded",
                    ADAPTER_ID,
                    args.address,
                    {
                        "text": REPLY_BODY,
                        "reply_native_ref": str(REPLY_TARGET),
                        "reply_fallback_text": REPLY_FALLBACK,
                    },
                )
            )
        elif args.action == "flood-429":
            control(
                args.base,
                "/__control/script",
                {
                    "method": "sendChatAction",
                    "responses": [
                        {"fault": "flood", "retry_after": FLOOD_RETRY_AFTER}
                    ],
                },
            )
            from medre.core.contracts import AdapterSendError

            try:
                await adapter.send_typing(
                    TypingUpdate(
                        target=TypingTarget(ADAPTER_ID, args.address),
                        timeout_seconds=5.0,
                    )
                )
            except AdapterSendError as limited:
                if limited.retry_after_seconds != FLOOD_RETRY_AFTER:
                    raise RuntimeError(
                        f"adapter surfaced retry_after_seconds="
                        f"{limited.retry_after_seconds}, expected {FLOOD_RETRY_AFTER}"
                    ) from None
            else:
                raise RuntimeError(
                    "the adapter did not surface the scripted 429 as a retry"
                )
        elif args.action == "send-timeout":
            control(
                args.base,
                "/__control/script",
                {"method": "sendMessage", "responses": [{"fault": "timeout", "seconds": 30}]},
            )
            from medre.core.contracts import AdapterPermanentError

            try:
                await adapter.deliver(
                    RenderingResult(
                        "athead-timeout", ADAPTER_ID, args.chat, {"text": HOLD_BODY}
                    )
                )
            except AdapterPermanentError:
                pass  # acceptance is unknown: exactly one unanswered attempt
            else:
                raise RuntimeError("the adapter accepted a send the fake never answered")
        else:  # argparse restricts, but stay closed
            raise RuntimeError(f"unknown action {args.action!r}")
    finally:
        await adapter.stop()
    return facts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "action",
        choices=("typing", "reaction", "edit", "degraded-reply", "flood-429", "send-timeout"),
    )
    parser.add_argument("--base", default="http://telegram-fake:18080")
    parser.add_argument("--token", required=True)
    parser.add_argument("--chat", required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--topic", default="42")
    args = parser.parse_args()
    facts = asyncio.run(drive(args))
    print("ATHEAD-OK " + json.dumps({"action": args.action, **facts}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # the drive failed: say so loudly
        print(f"ATHEAD-FAIL {type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(1)
