"""At-head DISCORD adapter probe: drives the pinned adapter at its held
head against the fake Discord service (discord-fake) inside the one-shot
probe container. The probe only DRIVES; every scenario assertion reads the
fake's recorded control log on the host (lab/fake_assert.py).

No library patching: the adapter is exactly the held-head bytes. REST
reaches the fake through the lab-only redirect (the container carries
extra_hosts discord.com -> the TLS front and trusts the lab CA — the two
wiring lines lab/config/medre-adapter-discord.yaml records); the gateway
dials the fake's advertised ws://discord-fake:18081. Ingress events are
scripted through the fake's control plane (port 18082), exactly the
surface its report names.

Usage:
    python3 discord_probe.py ACTION [options]

    ACTION: typing | reaction | edit | delete | nonce-replay

Options:
    --control URL   fake control plane (default http://discord-fake:18082)
    --token STR     the hikari-shaped fixture token around bot id 900…
    --channel STR   the auto-seeded allowlisted channel id

The probe prints progress lines and finishes with `ATHEAD-OK {json}` on
success (the native ids the scenario's log assertions need); any failure
exits nonzero with the error on stderr.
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

ADAPTER_ID = "discord-lane"
CUSTOM_EMOJI_MENTION = "<:medrelab:900000000000000301>"
UNICODE_EMOJI = "\U0001f680"
EDITED_TEXT = "after edit"
HUMAN_ORIGINAL = "human original"
HUMAN_EDITED = "human edited"
DELETE_BODY = "delete target"
REPLAY_BODY = "replayed once"
CHANGED_BODY = "different body"
_RESULT_COUNTER = iter(range(10_000))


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


def render(channel: str, payload: dict, *, event_id: str | None = None):
    from medre.core.rendering.renderer import RenderingResult

    return RenderingResult(
        event_id=event_id or f"athead-{next(_RESULT_COUNTER)}",
        target_adapter=ADAPTER_ID,
        target_channel=channel,
        payload=payload,
        delivery_plan_id="plan-athead",
    )


async def drive(args: argparse.Namespace) -> dict:
    from medre.adapters.discord.adapter import DiscordAdapter
    from medre.adapters.discord.config import DiscordConfig
    from medre.core.contracts import AdapterContext
    from medre.core.contracts.typing import TypingTarget, TypingUpdate
    from medre.core.events.kinds import EventKind

    admitted: list = []
    wanted = asyncio.Event()

    async def admit(event, provenance=None, attachment=None):
        admitted.append(event)
        if getattr(event, "event_kind", "") in (
            EventKind.MESSAGE_EDITED,
            EventKind.MESSAGE_DELETED,
        ):
            wanted.set()
        return True

    async def publish_inbound(event):
        admitted.append(event)

    async def publish_typing(signal):
        return True

    context = AdapterContext(
        adapter_id=ADAPTER_ID,
        publish_inbound=publish_inbound,
        logger=logging.getLogger("athead-discord"),
        clock=lambda: datetime.now(UTC),
        shutdown_event=asyncio.Event(),
        admit_inbound=admit,
        publish_typing=publish_typing,
    )
    config = DiscordConfig(
        adapter_id=ADAPTER_ID,
        channel_allowlist=(args.channel,),
        bot_token=args.token,
    )
    adapter = DiscordAdapter(config)
    # Startup crosses the real redirect (REST) and dials the advertised
    # gateway; both are the lab's delivered wiring, so failures here are
    # loud drive failures, not skips.
    await adapter.start(context)
    facts: dict = {}
    try:
        if args.action == "typing":
            await adapter.send_typing(
                TypingUpdate(
                    TypingTarget(ADAPTER_ID, args.channel),
                    10.0,
                )
            )
        elif args.action == "reaction":
            sent = await adapter.deliver(render(args.channel, {"text": "reaction target"}))
            message_id = sent.native_message_id
            await adapter.deliver(
                render(
                    args.channel,
                    {"reaction": CUSTOM_EMOJI_MENTION, "reaction_target": message_id},
                )
            )
            await adapter.deliver(
                render(
                    args.channel,
                    {"reaction": UNICODE_EMOJI, "reaction_target": message_id},
                )
            )
            facts["message_id"] = message_id
        elif args.action == "edit":
            sent = await adapter.deliver(render(args.channel, {"text": "before edit"}))
            relay_message_id = sent.native_message_id
            await adapter.deliver(
                render(args.channel, {"edit": relay_message_id, "text": EDITED_TEXT})
            )
            human = control(
                args.control,
                "/control/messages",
                {
                    "channel_id": args.channel,
                    "content": HUMAN_ORIGINAL,
                    "author_id": args.human_author,
                },
            )
            control(
                args.control,
                "/control/edit",
                {
                    "channel_id": args.channel,
                    "message_id": human["id"],
                    "content": HUMAN_EDITED,
                    "author_id": args.human_author,
                },
            )
            await asyncio.wait_for(wanted.wait(), 15)
            facts["relay_message_id"] = relay_message_id
            facts["human_message_id"] = human["id"]
        elif args.action == "delete":
            sent = await adapter.deliver(render(args.channel, {"text": DELETE_BODY}))
            relay_message_id = sent.native_message_id
            await adapter.deliver(render(args.channel, {"delete": relay_message_id}))
            foreign = control(
                args.control,
                "/control/messages",
                {
                    "channel_id": args.channel,
                    "content": "foreign target",
                    "author_id": args.human_author,
                },
            )
            control(
                args.control,
                "/control/delete",
                {"channel_id": args.channel, "message_id": foreign["id"]},
            )
            await asyncio.wait_for(wanted.wait(), 15)
            facts["relay_message_id"] = relay_message_id
            facts["foreign_message_id"] = foreign["id"]
        elif args.action == "nonce-replay":
            replay = render(args.channel, {"text": REPLAY_BODY})
            first = await adapter.deliver(replay)
            second = await adapter.deliver(replay)
            if second.native_message_id != first.native_message_id:
                raise RuntimeError(
                    "the fake answered a nonce replay with a fresh id "
                    f"({first.native_message_id} -> {second.native_message_id})"
                )
            changed = render(
                args.channel, {"text": CHANGED_BODY}, event_id=replay.event_id
            )
            third = await adapter.deliver(changed)
            if third.native_message_id == first.native_message_id:
                raise RuntimeError("a changed body reused the replayed native id")
            facts["first_message_id"] = first.native_message_id
        else:  # argparse restricts, but stay closed
            raise RuntimeError(f"unknown action {args.action!r}")
    finally:
        await adapter.stop(5)
    return facts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "action", choices=("typing", "reaction", "edit", "delete", "nonce-replay")
    )
    parser.add_argument("--control", default="http://discord-fake:18082")
    parser.add_argument("--token", required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--human-author", required=True)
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
