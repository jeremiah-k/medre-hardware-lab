"""Loopback Telegram fixture: exact ``allowed_updates`` subscription contract.

The loopback fixture serves only update types the candidate wheel actually
declared at ``getUpdates``. Two documented subscription sets are accepted,
order-insensitively: the released 0.3.x line subscribes to exactly
``{"message"}`` and the 0.4.0 line additionally decodes edits and reactions
(``{"message", "edited_message", "message_reaction"}``). Any extra or
missing update type must fail the wire gate instead of silently widening
what the fixture may deliver.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("aiohttp", reason="fixture module needs aiohttp")

ROOT = Path(__file__).resolve().parents[1]
CHAT_SERVICES = ROOT / "lab" / "chat-services"

LEGACY = ["message"]
MODERN = ["edited_message", "message_reaction", "message"]


def load_fixtures():
    spec = importlib.util.spec_from_file_location(
        "chat_wire_boundaries", CHAT_SERVICES / "wire_boundaries.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(CHAT_SERVICES))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(CHAT_SERVICES))
    return module


@pytest.fixture(scope="module")
def wb():
    return load_fixtures()


def _needs_bot_runtime():
    pytest.importorskip("aiogram", reason="boundary needs the aiogram client")
    pytest.importorskip(
        "medre.adapters.telegram.session", reason="boundary patches the adapter client"
    )


async def _post_updates(base, allowed_updates):
    import aiohttp

    async with aiohttp.ClientSession() as http:
        async with http.post(
            f"{base}/bot99:loopback-qualification-dummy/getupdates",
            data={
                "allowed_updates": json.dumps(allowed_updates),
                "timeout": "1",
                "offset": "0",
            },
        ) as response:
            body = await response.read()
            return response.status, body


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(LEGACY),
        json.dumps(MODERN),
        '["message", "message_reaction", "edited_message"]',
        '["message_reaction", "edited_message", "message", "message"]',
    ],
)
def test_accepts_documented_subscriptions(wb, raw):
    assert wb.telegram_subscription(raw) is not None


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        '["message", "edited_message"]',
        '["edited_message"]',
        '["message", "channel_post"]',
        '["message", "edited_message", "message_reaction", "channel_post"]',
        "message",
        '["message", 3]',
        "not json",
    ],
)
def test_rejects_undocumented_subscriptions(wb, raw):
    assert wb.telegram_subscription(raw) is None


async def test_endpoint_accepts_legacy_and_modern(wb):
    """The served endpoint answers a documented subscription in either train."""
    _needs_bot_runtime()
    async with wb.telegram_boundary() as boundary:
        for allowed in (LEGACY, MODERN, list(reversed(MODERN))):
            status, body = await _post_updates(boundary.base, allowed)
            assert status == 200
            assert json.loads(body) == {"ok": True, "result": []}


async def test_endpoint_rejects_extra_subscription_type(wb):
    _needs_bot_runtime()
    async with wb.telegram_boundary() as boundary:
        status, _ = await _post_updates(boundary.base, ["message", "channel_post"])
        assert status == 500


async def test_endpoint_rejects_omitted_subscription_type(wb):
    _needs_bot_runtime()
    async with wb.telegram_boundary() as boundary:
        status, _ = await _post_updates(boundary.base, ["message", "edited_message"])
        assert status == 500
