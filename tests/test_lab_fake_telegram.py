"""Lab fake Telegram Bot API harness.

Fake-only tests below exercise the fake with the standard library alone.
The SDK harness drives the REAL medre Telegram adapter at the lab-held
head (aiogram over real HTTP) against the fake and asserts every scenario
from the fake's recorded request log, never from adapter return values.
The SDK harness needs ``aiogram`` plus ``medre-adapter-telegram`` at the
held head; those imports are skipped cleanly when absent (adding them to
the lab dev extras is an owner decision, not made here).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.fakes.telegram import TelegramFake  # noqa: E402

CHAT = -1001234567890
TOPIC = 42
ADDRESS = f"{CHAT}/{TOPIC}"
PLAIN = str(CHAT)
ALLOWED_UPDATES = ["message", "edited_message", "message_reaction"]


def _post(
    base_url: str,
    path: str,
    *,
    form: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10,
) -> tuple[int, dict]:
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
    else:
        data = body or b"{}"
        headers = {"Content-Type": "application/json"}
    request = urllib.request.Request(
        base_url + path, data=data, headers=headers, method="POST"
    )
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:  # fault statuses are the point
        return error.code, json.loads(error.read())
    with response:
        return response.status, json.loads(response.read())


def _require_sdk() -> None:
    pytest.importorskip(
        "aiogram", reason="telegram SDK harness needs aiogram 3.34 at the held head"
    )
    pytest.importorskip(
        "medre.core.contracts", reason="telegram SDK harness needs the medre core"
    )
    pytest.importorskip(
        "medre.adapters.telegram.adapter",
        reason="telegram SDK harness needs medre-adapter-telegram at the held head",
    )


# ---------------------------------------------------------------------------
# Fake-only tests (stdlib clients; no SDK dependency)
# ---------------------------------------------------------------------------


@pytest.fixture
def fake():
    with TelegramFake() as fake:
        yield fake


def test_records_method_payload_order_and_status(fake):
    _post(
        fake.base_url,
        f"/bot{fake.token}/sendMessage",
        form={"chat_id": CHAT, "text": "one"},
    )
    _post(fake.base_url, f"/bot{fake.token}/getMe")
    entries = fake.log()
    assert [entry.method for entry in entries] == ["sendmessage", "getme"]
    assert entries[0].payload == {"chat_id": str(CHAT), "text": "one"}
    assert entries[0].status == 200 and entries[0].responded
    assert entries[1].payload == {}
    # The log is queryable over HTTP too.
    with urllib.request.urlopen(
        fake.base_url + "/__control/log?method=sendmessage", timeout=5
    ) as response:
        page = json.loads(response.read())
    assert [entry["method"] for entry in page["entries"]] == ["sendmessage"]
    assert page["entries"][0]["payload"]["text"] == "one"
    with urllib.request.urlopen(
        fake.base_url + f"/__control/log?since={entries[0].seq}", timeout=5
    ) as response:
        assert [
            entry["method"] for entry in json.loads(response.read())["entries"]
        ] == ["getme"]
    with urllib.request.urlopen(
        fake.base_url + "/__control/state", timeout=5
    ) as response:
        assert json.loads(response.read())["log_size"] == 2


def test_default_results_and_echoed_send(fake):
    _, me = _post(fake.base_url, f"/bot{fake.token}/getMe")
    assert me == {"ok": True, "result": me["result"]}
    assert me["result"]["is_bot"] is True and "id" in me["result"]
    _, webhook = _post(fake.base_url, f"/bot{fake.token}/getWebhookInfo")
    assert webhook["result"]["url"] == ""
    _, sent = _post(
        fake.base_url,
        f"/bot{fake.token}/sendMessage",
        form={"chat_id": CHAT, "text": "body", "message_thread_id": TOPIC},
    )
    message = sent["result"]
    assert message["chat"] == {"id": CHAT, "type": "supergroup"}
    assert message["text"] == "body"
    assert message["message_thread_id"] == TOPIC and message["is_topic_message"] is True
    _, action = _post(
        fake.base_url,
        f"/bot{fake.token}/sendChatAction",
        form={"chat_id": CHAT, "action": "typing"},
    )
    _, reaction = _post(
        fake.base_url,
        f"/bot{fake.token}/setMessageReaction",
        form={"chat_id": CHAT, "message_id": 555},
    )
    assert action["result"] is True and reaction["result"] is True
    # Unknown methods are recorded and refused like Telegram refuses them.
    status, missing = _post(fake.base_url, f"/bot{fake.token}/getBusinessConnection")
    assert status == 404 and missing["error_code"] == 404
    assert fake.log(method="getbusinessconnection")[0].status == 404
    # A wrong token is refused with the Telegram unauthorized shape.
    status, refused = _post(fake.base_url, "/bot999:wrong-token/sendMessage", form={})
    assert status == 401 and refused["error_code"] == 401


def test_fault_shapes_are_scripted_per_method(fake):
    fake.script(
        "sendChatAction",
        [
            {"fault": "bad_request", "description": "Bad Request: chat not found"},
            {"fault": "forbidden"},
            {"fault": "not_found"},
            {"fault": "flood", "retry_after": 7},
        ],
    )
    status, first = _post(
        fake.base_url, f"/bot{fake.token}/sendChatAction", form={"chat_id": CHAT}
    )
    assert status == 400 and first["description"] == "Bad Request: chat not found"
    status, second = _post(
        fake.base_url, f"/bot{fake.token}/sendChatAction", form={"chat_id": CHAT}
    )
    assert status == 403 and "blocked" in second["description"]
    status, third = _post(
        fake.base_url, f"/bot{fake.token}/sendChatAction", form={"chat_id": CHAT}
    )
    assert status == 404 and third["error_code"] == 404
    status, fourth = _post(
        fake.base_url, f"/bot{fake.token}/sendChatAction", form={"chat_id": CHAT}
    )
    assert status == 429
    assert fourth["parameters"] == {"retry_after": 7}
    statuses = [entry.status for entry in fake.log(method="sendchataction")]
    assert statuses == [400, 403, 404, 429]
    # Scripts are consumed FIFO; the next call takes the default path again.
    _, fifth = _post(
        fake.base_url, f"/bot{fake.token}/sendChatAction", form={"chat_id": CHAT}
    )
    assert fifth["ok"] is True
    assert fake.log(method="sendchataction")[-1].status == 200


def test_timeout_fault_holds_then_serves(fake):
    fake.script("sendMessage", [{"fault": "timeout", "seconds": 2}])
    start = time.monotonic()
    status, sent = _post(
        fake.base_url,
        f"/bot{fake.token}/sendMessage",
        form={"chat_id": CHAT, "text": "late"},
        timeout=15,
    )
    assert time.monotonic() - start >= 2
    assert status == 200 and sent["result"]["text"] == "late"


def test_get_updates_offset_confirm_and_long_poll(fake):
    first = fake.queue_update({"message": {"message_id": 1}})
    second = fake.queue_update(fake.build_update("message"))
    _, batch = _post(
        fake.base_url, f"/bot{fake.token}/getUpdates", form={"timeout": "0"}
    )
    assert [update["update_id"] for update in batch["result"]] == [first, second]
    # A lower offset confirms nothing smaller semantics: offset names the
    # first wanted update; smaller IDs stay pending until exceeded.
    _, shifted = _post(
        fake.base_url,
        f"/bot{fake.token}/getUpdates",
        form={"offset": str(first + 1), "timeout": "0"},
    )
    assert [update["update_id"] for update in shifted["result"]] == [second]
    _, confirmed = _post(
        fake.base_url,
        f"/bot{fake.token}/getUpdates",
        form={"offset": str(second + 1), "timeout": "0"},
    )
    assert confirmed["result"] == []
    # Long poll wakes early when an update lands mid-hold.
    import threading

    def feed():
        time.sleep(0.2)
        fake.queue_update({"message": {"message_id": 3}})

    threading.Thread(target=feed).start()
    start = time.monotonic()
    _, waited = _post(
        fake.base_url, f"/bot{fake.token}/getUpdates", form={"timeout": "5"}
    )
    assert time.monotonic() - start < 4
    assert waited["result"][0]["message"]["message_id"] == 3


def test_built_updates_carry_the_gated_fields(fake):
    edit = fake.build_update("edited_message", topic=TOPIC, text="edited body")
    message = edit["edited_message"]
    assert message["edit_date"] > 0 and message["text"] == "edited body"
    assert message["message_thread_id"] == TOPIC
    assert message["chat"]["type"] == "supergroup"
    assert message["from"]["is_bot"] is False
    reaction = fake.build_update("message_reaction", emoji="👍")["message_reaction"]
    assert reaction["new_reaction"] == [{"type": "emoji", "emoji": "👍"}]
    assert reaction["chat"]["is_forum"] is False
    with pytest.raises(ValueError):
        fake.build_update("channel_post")


def test_reset_clears_everything(fake):
    fake.script("sendMessage", [{"fault": "flood", "retry_after": 3}])
    fake.queue_update(fake.build_update("message"))
    _post(fake.base_url, f"/bot{fake.token}/sendMessage", form={"chat_id": CHAT})
    _post(fake.base_url, "/__control/reset", body=b"{}")
    assert fake.log() == []
    assert fake.state()["queued_updates"] == 0
    assert fake.state()["scripted_methods"] == []
    status, fresh = _post(
        fake.base_url, f"/bot{fake.token}/sendMessage", form={"chat_id": CHAT}
    )
    assert status == 200  # script cleared, echo path back
    assert fresh["result"]["message_id"] == fake.state()["next_message_id"] - 1


# ---------------------------------------------------------------------------
# SDK harness: the real adapter at its held head over real HTTP
# ---------------------------------------------------------------------------


def _context(admit):
    from medre.core.contracts import AdapterContext

    return AdapterContext(
        adapter_id="telegram_bridge",
        publish_inbound=AsyncMock(),
        logger=logging.getLogger("test_lab_fake_telegram"),
        clock=lambda: datetime.now(UTC),
        shutdown_event=asyncio.Event(),
        admit_inbound=admit,
    )


@pytest.fixture
async def sdk(fake, monkeypatch):
    _require_sdk()
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer

    from medre.adapters.telegram import session as session_module
    from medre.adapters.telegram.adapter import TelegramAdapter
    from medre.adapters.telegram.config import TelegramConfig

    # Route the adapter's own Bot through the real aiogram HTTP session to
    # the fake; every other line of the held-head adapter runs unchanged.
    api = TelegramAPIServer.from_base(fake.base_url)
    monkeypatch.setattr(
        session_module,
        "Bot",
        lambda token: Bot(token, session=AiohttpSession(api=api)),
    )
    admitted: list = []
    admitted_edit = asyncio.Event()

    async def admit(event, provenance, *, attachment=None):
        from medre.core.ingress.types import AdmissionResult

        admitted.append(event)
        admitted_edit.set()
        return AdmissionResult(event.event_id, True, provenance, "pending")

    adapter = TelegramAdapter(
        TelegramConfig("telegram_bridge", (ADDRESS, PLAIN), fake.token)
    )
    await adapter.start(_context(admit))
    try:
        yield SimpleNamespace(
            fake=fake,
            adapter=adapter,
            admitted=admitted,
            admitted_edit=admitted_edit,
        )
    finally:
        await adapter.stop()


async def _wait_log(fake, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for entry in fake.log():
            if predicate(entry):
                return entry
        await asyncio.sleep(0.02)
    pytest.fail("expected recorded request never appeared")


async def test_bot_api_surface_is_recorded_in_startup_order(sdk):
    fake = sdk.fake
    entries = await _wait_log(fake, lambda e: e.method == "getupdates")
    assert [entry.method for entry in fake.log()[:3]] == [
        "getme",
        "getwebhookinfo",
        "getupdates",
    ]
    assert all(entry.status == 200 for entry in fake.log()[:3])
    # The session's one long-poll consumer shape is on the wire.
    assert entries.payload.get("timeout") == "1"
    assert json.loads(entries.payload["allowed_updates"]) == ALLOWED_UPDATES


async def test_typing_action_is_recorded(sdk):
    from medre.core.contracts.typing import TypingTarget, TypingUpdate

    await sdk.adapter.send_typing(
        TypingUpdate(
            target=TypingTarget("telegram_bridge", ADDRESS), timeout_seconds=5.0
        )
    )
    entries = sdk.fake.log(method="sendchataction")
    assert len(entries) == 1
    entry = entries[0]
    assert entry.status == 200
    assert entry.payload["chat_id"] == str(CHAT)
    assert entry.payload["action"] == "typing"
    assert entry.payload["message_thread_id"] == str(TOPIC)


async def test_native_reaction_is_recorded(sdk):
    from medre.core.rendering.renderer import RenderingResult

    await sdk.adapter.deliver(
        RenderingResult(
            "source",
            "telegram_bridge",
            PLAIN,
            {"reaction_native_ref": "555", "reaction_emoji": "👍"},
        )
    )
    entries = sdk.fake.log(method="setmessagereaction")
    assert len(entries) == 1
    entry = entries[0]
    assert entry.status == 200
    assert entry.payload["chat_id"] == str(CHAT)
    assert entry.payload["message_id"] == "555"
    assert json.loads(entry.payload["reaction"]) == [{"type": "emoji", "emoji": "👍"}]


async def test_edited_update_is_consumed_with_confirming_offset(sdk):
    fake = sdk.fake
    edit_id = fake.queue_update(
        fake.build_update(
            "edited_message", topic=TOPIC, message_id=77, text="edited body"
        )
    )
    # The wait condition is the durable admission boundary; the evidence
    # below is the fake's recorded wire traffic.
    await asyncio.wait_for(sdk.admitted_edit.wait(), 10)
    entry = await _wait_log(
        fake,
        lambda e: e.method == "getupdates"
        and e.payload.get("offset") == str(edit_id + 1),
    )
    # The confirming poll only advances after the adapter's edit admission
    # returned, so this offset is the wire proof the edit completed; the
    # request itself is the confirmation under Telegram's offset contract.
    assert entry.payload.get("timeout") == "20"
    assert json.loads(entry.payload["allowed_updates"]) == ALLOWED_UPDATES
    assert len(sdk.admitted) == 1


async def test_deleted_reply_target_refuses_then_degrades_inline(sdk):
    fake = sdk.fake
    from medre.core.rendering.renderer import RenderingResult

    fake.script(
        "sendMessage",
        [
            {
                "fault": "bad_request",
                "description": "Bad Request: message to be replied not found",
            }
        ],
    )
    await sdk.adapter.deliver(
        RenderingResult(
            "source",
            "telegram_bridge",
            ADDRESS,
            {
                "text": "relay body",
                "reply_native_ref": "444",
                "reply_fallback_text": "orig quote",
            },
        )
    )
    entries = fake.log(method="sendmessage")
    assert len(entries) == 2
    native, degraded = entries
    # The pinned reply target hit the wire and was refused with 400.
    assert json.loads(native.payload["reply_parameters"]) == {
        "chat_id": CHAT,
        "message_id": 444,
    }
    assert native.status == 400
    assert native.payload["message_thread_id"] == str(TOPIC)
    # The inline degraded re-send carries no reply parameters and keeps the
    # reply context in the delivered text.
    assert "reply_parameters" not in degraded.payload
    assert degraded.status == 200
    assert degraded.payload["text"] == "[replying to: orig quote] relay body"
    assert degraded.payload["message_thread_id"] == str(TOPIC)


async def test_flood_fault_surfaces_retry_after(sdk):
    from medre.core.contracts import AdapterSendError
    from medre.core.contracts.typing import TypingTarget, TypingUpdate

    sdk.fake.script("sendChatAction", [{"fault": "flood", "retry_after": 3}])
    with pytest.raises(AdapterSendError) as limited:
        await sdk.adapter.send_typing(
            TypingUpdate(
                target=TypingTarget("telegram_bridge", ADDRESS), timeout_seconds=5.0
            )
        )
    assert limited.value.retry_after_seconds == 3
    entries = sdk.fake.log(method="sendchataction")
    assert len(entries) == 1  # retry stays with core; no second wire attempt
    assert entries[0].status == 429


async def test_timeout_fault_leaves_acceptance_unknown(sdk):
    from medre.core.contracts import AdapterPermanentError
    from medre.core.rendering.renderer import RenderingResult

    sdk.fake.script("sendMessage", [{"fault": "timeout", "seconds": 30}])
    with pytest.raises(AdapterPermanentError):
        await sdk.adapter.deliver(
            RenderingResult("source", "telegram_bridge", PLAIN, {"text": "held body"})
        )
    entries = sdk.fake.log(method="sendmessage")
    assert len(entries) == 1  # exactly one unanswered wire attempt
    assert entries[0].payload["text"] == "held body"
    assert entries[0].payload["chat_id"] == str(CHAT)
