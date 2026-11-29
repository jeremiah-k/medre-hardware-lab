"""Negative controls for command ownership and evidence boundaries."""

from __future__ import annotations

import asyncio
import sys
from enum import Enum, auto
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import openhop_config_render as render  # noqa: E402
import openhop_peer_probe as peer  # noqa: E402
from openhop_bridge_store_select import (  # noqa: E402
    select_nonce_events,
    store_failures,
)


def test_identity_file_is_private_and_reused(tmp_path):
    path = tmp_path / "secrets.env"
    values = render.credentials(path, ("OPENHOP_",))
    assert path.stat().st_mode & 0o777 == 0o600
    assert render.credentials(path, ("OPENHOP_",)) == values
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete"):
        render.credentials(path, ("OPENHOP_",))
    assert path.read_text() == ""


def test_one_event_cannot_own_both_outbox_deliveries():
    directions = {"nonce-a": ("a", "r1", "b"), "nonce-b": ("b", "r2", "a")}
    events = [
        {
            "event_id": "a",
            "source_adapter": "a",
            "source_native_message_id": "1",
            "payload": "nonce-a",
        },
        {
            "event_id": "b",
            "source_adapter": "b",
            "source_native_message_id": "2",
            "payload": "nonce-b",
        },
    ]
    deliveries = [
        {"event_id": "a", "route_id": "r1", "target_adapter": "b", "status": "sent"},
        {"event_id": "b", "route_id": "r2", "target_adapter": "a", "status": "sent"},
    ]
    state = {
        "canonical_events": events,
        "delivery_receipts": deliveries,
        "delivery_outbox": deliveries,
    }
    assert not store_failures(select_nonce_events(state, directions), directions)
    state["delivery_outbox"] = [deliveries[0], {**deliveries[1], "event_id": "a"}]
    failures = store_failures(select_nonce_events(state, directions), directions)
    assert any("b: expected one outbox" in item for item in failures)


def test_notification_and_send_cannot_overlap_initial_fetch(monkeypatch):
    class Kind(Enum):
        CHANNEL_MSG_RECV = auto()
        CONTACT_MSG_RECV = auto()
        MESSAGES_WAITING = auto()
        DISCONNECTED = auto()
        NO_MORE_MSGS = auto()
        OK = auto()
        ERROR = auto()

    monkeypatch.setitem(sys.modules, "meshcore", SimpleNamespace(EventType=Kind))

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()
        callbacks = {}
        calls = []
        active = 0

        async def fetch():
            nonlocal active
            assert active == 0
            active += 1
            calls.append("get")
            entered.set()
            try:
                await release.wait()
                return SimpleNamespace(type=Kind.NO_MORE_MSGS)
            finally:
                active -= 1

        async def send(_channel, _text):
            assert active == 0
            calls.append("send")
            return SimpleNamespace(type=Kind.OK)

        def subscribe(kind, callback):
            callbacks[kind] = callback
            return kind

        client = SimpleNamespace(
            commands=SimpleNamespace(get_msg=fetch, send_chan_msg=send),
            subscribe=subscribe,
            unsubscribe=lambda kind: callbacks.pop(kind),
        )
        drain = peer.MCDrain()
        await drain.start(client)
        try:
            await asyncio.wait_for(entered.wait(), 1)
            callbacks[Kind.MESSAGES_WAITING](None)
            sending = asyncio.create_task(drain.send(client, 0, "nonce"))
            await asyncio.sleep(0)
            assert calls == ["get"]
            release.set()
            await asyncio.wait_for(sending, 1)
            assert calls[:2] == ["get", "send"]
        finally:
            release.set()
            await drain.stop(client)
        assert not callbacks

    asyncio.run(exercise())
