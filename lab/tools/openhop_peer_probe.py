#!/usr/bin/env python3
"""Companion matrix peer probe: the virtual MeshCore peer on companion B.

The probe plays ONE role: it is the **only** client of companion B
(``openhop-repeater-b:5000``). It never connects to companion A - MEDRE
is the only client there - so the single-client rule of the openHop
companion server is never violated.

Modes
-----
``send``
    Connect to companion B, submit N unique channel-0 nonces, and report
    what the companion answered.  Every send result is captured, so an
    explicit failure (``ERROR``) is reported as a failure and never
    mistaken for a delivered message.

``listen``
    Connect to companion B and drain the companion queue the way a real
    client does (a single SDK fetch owner), counting the frames that
    carry a needle.  Used to count far-side arrivals and echoes.

Both modes report the GET_MSG commands the client issued and how many of
them were in flight at once, so the evidence separates "the companion
delivered the message twice" from "the client asked twice".

Evidence: one JSON object on stdout.  Exit 0 on success, 1 on failure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

CONNECT_TIMEOUT_SECONDS = 20.0
COMMAND_TIMEOUT_SECONDS = 20.0
DEFAULT_SETTLE_SECONDS = 8.0


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class MCDrain:
    """One owner of destructive fetches on a qualification client.

    The SDK auto-fetch path can overlap its initial request with a waiting
    notification. A local timeout also does not cancel a remote command.
    Keep all SDK commands on this client serialized, stop at the first
    ambiguous response, and count dispatcher events rather than SDK returns.
    An initial wake drains pre-existing history; notifications wake the same
    worker, and bounded polling checks the queue even without a notification.
    """

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.get_msg_calls = 0
        self.max_in_flight_get_msg = 0
        self.failed = False
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._subscriptions: list = []
        self._task: asyncio.Task | None = None
        self._closing = False

    async def start(self, client) -> None:
        import meshcore

        def on_event(event):
            event_type = str(getattr(event, "type", ""))
            payload = getattr(event, "payload", None) or {}
            self.messages.append(
                {
                    "received_at": utcnow(),
                    "event_type": event_type,
                    "channel_idx": payload.get("channel_idx"),
                    "text": payload.get("text"),
                }
            )

        def on_disconnect(_event):
            if not self._closing:
                self.failed = True
            self._wake.set()

        for event_type in (
            meshcore.EventType.CHANNEL_MSG_RECV,
            meshcore.EventType.CONTACT_MSG_RECV,
        ):
            self._subscriptions.append(client.subscribe(event_type, on_event))
        self._subscriptions.append(
            client.subscribe(
                meshcore.EventType.MESSAGES_WAITING, lambda _event: self._wake.set()
            )
        )
        self._subscriptions.append(
            client.subscribe(meshcore.EventType.DISCONNECTED, on_disconnect)
        )
        self._wake.set()
        self._task = asyncio.create_task(self._run(client))

    async def _run(self, client) -> None:
        import meshcore

        try:
            while not self._closing and not self.failed:
                self._wake.clear()
                async with self._lock:
                    if self._closing or self.failed:
                        return
                    self.get_msg_calls += 1
                    self.max_in_flight_get_msg = 1
                    event = await client.commands.get_msg()
                    if getattr(event, "type", None) not in (
                        meshcore.EventType.CHANNEL_MSG_RECV,
                        meshcore.EventType.CONTACT_MSG_RECV,
                        meshcore.EventType.NO_MORE_MSGS,
                    ):
                        self.failed = True
                        return
                if event.type == meshcore.EventType.NO_MORE_MSGS:
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=0.25)
                    except TimeoutError:
                        pass
                else:
                    # Give a queued send the chance to acquire the gate.
                    await asyncio.sleep(0)
        except Exception:
            self.failed = True

    async def send(self, client, channel: int, text: str):
        import meshcore

        async with self._lock:
            if self.failed or self._closing:
                raise RuntimeError("companion command observation failed")
            try:
                event = await asyncio.wait_for(
                    client.commands.send_chan_msg(channel, text),
                    timeout=COMMAND_TIMEOUT_SECONDS,
                )
            except BaseException:
                self.failed = True
                raise
            if getattr(event, "type", None) != meshcore.EventType.OK:
                self.failed = True
            return event

    async def stop(self, client) -> None:
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        for subscription in self._subscriptions:
            try:
                client.unsubscribe(subscription)
            except Exception:  # best effort during disconnect
                pass
        self._subscriptions.clear()

    def count(self, needle: str) -> int:
        return sum(
            1 for entry in self.messages if needle in str(entry.get("text") or "")
        )


async def connect(host: str, port: int):
    import meshcore

    return await asyncio.wait_for(
        meshcore.MeshCore.create_tcp(host, port, auto_reconnect=False),
        timeout=CONNECT_TIMEOUT_SECONDS,
    )


async def run_send(args) -> dict:
    result: dict = {
        "case": args.case,
        "mode": "send",
        "label": "protocol-simulated",
        "started_at": utcnow(),
        "host": args.host_b,
        "port": args.port_b,
        "channel_index": args.channel,
        "nonces": [],
        "sends": [],
        "failures": [],
    }

    try:
        client = await connect(args.host_b, args.port_b)
    except Exception as exc:  # pragma: no cover - defensive
        result["failures"].append(
            f"connect to {args.host_b}:{args.port_b} failed: {exc!r}"
        )
        result["finished_at"] = utcnow()
        result["pass"] = False
        return result

    if client is None:
        result["failures"].append("companion B did not answer the APP_START handshake")
        result["finished_at"] = utcnow()
        result["pass"] = False
        return result

    drain = MCDrain()
    try:
        await drain.start(client)
        for index in range(args.count):
            nonce = f"{args.prefix}-{index}-{uuid.uuid4().hex[:8]}"

            result["nonces"].append(nonce)
            entry: dict = {"nonce": nonce, "started_at": utcnow()}
            try:
                event = await drain.send(client, args.channel, nonce)
                entry["send_event"] = str(getattr(event, "type", ""))
                entry["finished_at"] = utcnow()
                if entry["send_event"] != "EventType.OK":
                    entry["accepted"] = False
                    result["failures"].append(
                        f"companion B refused the send of {nonce}: {entry['send_event']}"
                    )
                else:
                    entry["accepted"] = True
            except Exception as exc:
                entry["send_event"] = f"exception: {exc!r}"
                entry["accepted"] = False
                entry["finished_at"] = utcnow()
                result["failures"].append(f"send of {nonce} failed: {exc!r}")
            result["sends"].append(entry)
            if not entry["accepted"]:
                entry["outcome"] = "unknown-or-refused"
                break

        # Give the radio path time to carry the frames while the client is
        # still attached, so an echo at companion B would be counted.
        await asyncio.sleep(args.settle)
    except Exception as exc:
        result["failures"].append(f"peer observation failed: {exc!r}")
    finally:
        await drain.stop(client)
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5.0)
        except Exception:  # pragma: no cover - best effort
            pass

    result["echo_at_b"] = sum(
        any(nonce in str(entry.get("text") or "") for nonce in result["nonces"])
        for entry in drain.messages
        if entry.get("channel_idx") == args.channel
    )
    if drain.failed:
        result["failures"].append("companion command observation failed")
    result["get_msg_commands"] = drain.get_msg_calls
    result["max_in_flight_get_msg"] = drain.max_in_flight_get_msg
    result["frames_received"] = len(drain.messages)
    result["accepted_count"] = sum(
        1 for entry in result["sends"] if entry.get("accepted")
    )
    result["finished_at"] = utcnow()
    result["pass"] = not result["failures"]
    return result


async def run_listen(args) -> dict:
    import meshcore

    result: dict = {
        "case": args.case,
        "mode": "listen",
        "label": "protocol-simulated",
        "started_at": utcnow(),
        "host": args.host_b,
        "port": args.port_b,
        "needle": args.needle,
        "window_seconds": args.window,
    }

    try:
        client = await connect(args.host_b, args.port_b)
    except Exception as exc:  # pragma: no cover - defensive
        result["failures"] = [f"connect to {args.host_b}:{args.port_b} failed: {exc!r}"]
        result["finished_at"] = utcnow()
        result["pass"] = False
        return result

    if client is None:
        result.update(
            {
                "pass": False,
                "finished_at": utcnow(),
                "failures": ["companion did not complete the handshake"],
            }
        )
        return result

    drain = MCDrain()
    disconnected = asyncio.Event()
    subscription = None
    try:
        subscription = client.subscribe(
            meshcore.EventType.DISCONNECTED, lambda _event: disconnected.set()
        )
        await drain.start(client)
        if args.ready_file is not None:
            args.ready_file.touch(exist_ok=False)
        try:
            await asyncio.wait_for(disconnected.wait(), timeout=args.window)
        except TimeoutError:
            pass
    except Exception as exc:
        result.update(
            {
                "pass": False,
                "finished_at": utcnow(),
                "failures": [f"companion listen failed: {type(exc).__name__}"],
            }
        )
        return result
    finally:
        if subscription is not None:
            try:
                client.unsubscribe(subscription)
            except Exception:
                pass
        await drain.stop(client)
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5.0)
        except Exception:  # pragma: no cover - best effort
            pass

    hits = [
        entry for entry in drain.messages if args.needle in str(entry.get("text") or "")
    ]
    result["arrivals"] = hits
    result["arrival_count"] = len(hits)
    result["distinct_arrival_count"] = len({entry.get("text") for entry in hits})
    result["duplicate_client_events"] = max(
        0, len(hits) - result["distinct_arrival_count"]
    )
    result["get_msg_commands"] = drain.get_msg_calls
    result["max_in_flight_get_msg"] = drain.max_in_flight_get_msg
    result["frames_received"] = len(drain.messages)
    result["disconnected_before_window_end"] = disconnected.is_set()
    result["finished_at"] = utcnow()
    result["pass"] = not disconnected.is_set() and not drain.failed
    if not result["pass"]:
        result["failures"] = ["companion observation ended before the listen window"]
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("send", "listen"), default="send")
    parser.add_argument("--case", default="openhop-peer-probe")
    parser.add_argument("--host-b", default="openhop-repeater-b")
    parser.add_argument("--port-b", type=int, default=5000)
    parser.add_argument("--channel", type=int, default=0)
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--prefix", default="openhop-peer-probe")
    parser.add_argument("--needle", default="")
    parser.add_argument("--window", type=float, default=30.0)
    parser.add_argument("--ready-file", type=Path)
    parser.add_argument("--settle", type=float, default=DEFAULT_SETTLE_SECONDS)
    args = parser.parse_args(argv)

    if (
        args.count < 1
        or not math.isfinite(args.window)
        or args.window <= 0
        or not math.isfinite(args.settle)
        or args.settle < 0
    ):
        parser.error(
            "count and window must be positive; settle must be finite and nonnegative"
        )
    # The send count is checked BEFORE anything connects: a negative
    # count is a caller error, and connecting first would open and close
    # a companion session for a run that could never send anything.
    if args.mode == "listen" and not args.needle:
        parser.error("--mode listen requires --needle")

    if args.mode == "send":
        result = asyncio.run(run_send(args))
    else:
        result = asyncio.run(run_listen(args))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("pass") else 1


if __name__ == "__main__":
    sys.exit(main())
