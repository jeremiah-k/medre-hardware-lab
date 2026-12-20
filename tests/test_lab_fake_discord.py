"""Verification: the real Discord adapter at its held head against the lab fake.

The adapter under test is the installed ``medre-adapter-discord`` distribution;
the suite refuses to run unless that distribution is provably the qualification
head ``cb589e94e550a04ec86b5eecfe4f4bf423786f23`` (pip's ``direct_url.json``)
against ``hikari==2.7.0``. Provision it with:

    uv pip install "medre @ git+https://github.com/jeremiah-k/medre.git@31cdb5bf7233f2308db42282a9f029426d68969d" \
                   "hikari==2.7.0" pytest pytest-asyncio
    uv pip install --no-deps \
                   "medre-adapter-discord @ git+https://github.com/jeremiah-k/medre-adapter-discord.git@cb589e94e550a04ec86b5eecfe4f4bf423786f23"

Transport finding: hikari dials whatever gateway URL the fake's
``/gateway/bot`` answers with (hikari 2.7.0 ``impl/shard.py:278`` calls
``ws_connect`` on it verbatim), so the gateway runs plain ``ws://`` with no
certificates. The REST base URL is the one thing the adapter cannot redirect
(it never passes ``rest_url`` to ``GatewayBot``, hikari
``impl/gateway_bot.py:340``), so this harness configures the library's
``rest_url`` at instantiation — the equivalent of endpoint configuration, not
an adapter change.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.metadata
import importlib.util
import json
import logging
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAKE_PATH = ROOT / "lab" / "fakes" / "discord" / "fake_discord.py"

HELD_HEAD = "cb589e94e550a04ec86b5eecfe4f4bf423786f23"
HIKARI_PIN = "2.7.0"

# hikari parses the token's first segment as the base64 bot user id before any
# request leaves, so the lab credential encodes the fake's bot identity.
_LAB_TOKEN = f"{base64.b64encode(str(900000000000000101).encode()).decode()}.cGF5bG9hZA.padpadpadpadpadpadpadpad"

CHANNEL = "123456789012345678"
ADAPTER_ID = "discord-lane"
CUSTOM_EMOJI_MENTION = "<:medrelab:900000000000000301>"
CUSTOM_EMOJI_REST = "medrelab:900000000000000301"
UNICODE_EMOJI = "\U0001f680"

logging.getLogger("hikari").setLevel(logging.WARNING)


def _load_fake_module():
    spec = importlib.util.spec_from_file_location("fake_discord", FAKE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["fake_discord"] = module
    spec.loader.exec_module(module)
    return module


fake_module = _load_fake_module()
FakeDiscord = fake_module.FakeDiscord

_missing = None
try:
    import hikari

    if importlib.metadata.version("hikari") != HIKARI_PIN:
        _missing = f"hikari must be pinned to {HIKARI_PIN}"
    else:

        dist = importlib.metadata.distribution("medre-adapter-discord")
        direct_url_files = [
            p for p in (Path(dist._path).parent / dist._path.name).glob("direct_url.json")
        ]
        commit = None
        for path in direct_url_files:
            commit = json.loads(path.read_text()).get("vcs_info", {}).get("commit_id")
        if commit != HELD_HEAD:
            _missing = (
                "installed medre-adapter-discord is not the held head "
                f"{HELD_HEAD[:12]} (found {commit})"
            )
except Exception as exc:  # noqa: BLE001 - provisioning guard
    _missing = f"{type(exc).__name__}: {exc}"

pytestmark = pytest.mark.skipif(_missing is not None, reason=f"adapter-at-head not provisioned: {_missing}")

if _missing is None:
    from medre.adapters.discord.adapter import DiscordAdapter
    from medre.adapters.discord.config import DiscordConfig
    from medre.core.contracts import (
        AdapterContext,
        AdapterPermanentError,
        AdapterSendError,
    )
    from medre.core.contracts.typing import TypingTarget, TypingUpdate
    from medre.core.events.kinds import EventKind
    from medre.core.rendering.renderer import RenderingResult


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def fake():
    instance = FakeDiscord(
        host="127.0.0.1", rest_port=18090, gateway_port=18091, control_port=18092
    )
    await instance.start()
    yield instance
    await instance.close()


class Harness:
    """The real adapter at the held head, wired to the fake for this test."""

    def __init__(self, fake) -> None:
        self.fake = fake
        self.admitted: list[object] = []
        self.typing: list[object] = []
        self.adapter: DiscordAdapter | None = None
        self._result_counter = iter(range(10_000))

    async def _admit(self, event, provenance=None, attachment=None):
        self.admitted.append(event)
        return True

    async def _publish_typing(self, signal):
        self.typing.append(signal)
        return True

    async def _publish_inbound(self, event):
        self.admitted.append(event)

    def _context(self) -> AdapterContext:
        return AdapterContext(
            adapter_id=ADAPTER_ID,
            publish_inbound=self._publish_inbound,
            logger=logging.getLogger("test.discord-adapter"),
            clock=lambda: datetime.now(UTC),
            shutdown_event=asyncio.Event(),
            admit_inbound=self._admit,
            publish_typing=self._publish_typing,
        )

    async def start(self) -> None:
        config = DiscordConfig(
            adapter_id=ADAPTER_ID,
            channel_allowlist=(CHANNEL,),
            bot_token=_LAB_TOKEN,
        )
        self.adapter = DiscordAdapter(config)
        await self.adapter.start(self._context())

    async def stop(self) -> None:
        if self.adapter is not None:
            await self.adapter.stop(5)
            self.adapter = None

    def render(self, payload: dict[str, object], *, event_id: str | None = None) -> RenderingResult:
        plan = "plan-lab-1"
        eid = event_id or f"lab-event-{next(self._result_counter)}"
        return RenderingResult(
            event_id=eid,
            target_adapter=ADAPTER_ID,
            target_channel=CHANNEL,
            payload=payload,
            delivery_plan_id=plan,
        )

    async def deliver(self, payload: dict[str, object], *, event_id: str | None = None):
        return await self.adapter.deliver(self.render(payload, event_id=event_id))

    async def send_text(self, text: str = "hello from the lab"):
        return await self.deliver({"text": text})

    async def wait_for(self, predicate, timeout: float = 10.0):
        """Poll a condition until it holds; no fixed sleeps."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            value = predicate()
            if value:
                return value
            await asyncio.sleep(0.02)
        return None

    async def wait_admitted(self, kind: str, timeout: float = 10.0):
        def found():
            for event in self.admitted:
                if _kind_of(event) == kind:
                    return event
            return None

        event = await self.wait_for(found, timeout)
        assert event is not None, f"no {kind} event admitted; have {[ _kind_of(e) for e in self.admitted ]}"
        return event


def _kind_of(event) -> str:
    return getattr(event, "event_kind", "")


def _payload_of(event) -> dict:
    payload = getattr(event, "payload", None)
    if isinstance(payload, (bytes, bytearray)):
        payload = json.loads(payload)
    return payload if isinstance(payload, dict) else {}


@pytest.fixture
async def harness(fake, monkeypatch):
    original_init = hikari.GatewayBot.__init__

    def patched_init(bot_self, token, **kwargs):
        kwargs.setdefault("rest_url", fake.rest_url)
        original_init(bot_self, token, **kwargs)

    monkeypatch.setattr(hikari.GatewayBot, "__init__", patched_init)
    instance = Harness(fake)
    await instance.start()
    yield instance
    await instance.stop()


# ---------------------------------------------------------------------------
# Surface and transport
# ---------------------------------------------------------------------------


async def test_fake_defaults_bind_the_contracted_fixed_ports():
    assert fake_module.REST_DEFAULT_PORT == 18080
    assert fake_module.GATEWAY_DEFAULT_PORT == 18081
    assert fake_module.CONTROL_DEFAULT_PORT == 18082
    probe = subprocess.run(
        [sys.executable, str(FAKE_PATH), "--help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    assert "--rest-port" in probe.stdout
    assert "--advertise-gateway" in probe.stdout


async def test_adapter_connects_over_plain_ws_and_validates_channels(fake, harness):
    assert harness.adapter._session.connected
    ready = fake.wait_for_log(lambda e: e.get("t") == "READY")
    assert await fake.wait_for_log(lambda e: e.get("event") == "identify") is not None
    assert await ready is not None
    get_channel = fake.log_entries(
        kind="rest", route="get_channel", path_glob=f"/api/v10/channels/{CHANNEL}"
    )
    assert get_channel and get_channel[0]["status"] == 200
    # Transport finding evidence: the advertised gateway URL is plain ws://.
    gateway_bot = fake.log_entries(kind="rest", route="gateway_bot")
    assert gateway_bot and gateway_bot[0]["path"] == "/api/v10/gateway/bot"
    assert fake.gateway_url.startswith("ws://")
    connect = [
        e
        for e in fake.log_entries(kind="gateway", event="connected")
        if e.get("framing") == "zlib"
    ]
    assert connect, "hikari must negotiate and the fake must serve zlib-stream framing"


async def test_native_typing_indicator_records_the_typing_route(fake, harness):
    update = TypingUpdate(TypingTarget(ADAPTER_ID, CHANNEL), 10.0)
    await harness.adapter.send_typing(update)
    entries = fake.log_entries(kind="rest", route="trigger_typing")
    assert entries, "typing pulse must hit POST /channels/{id}/typing"
    assert entries[0]["method"] == "POST"
    assert entries[0]["path"] == f"/api/v10/channels/{CHANNEL}/typing"
    assert entries[0]["status"] == 204


async def test_native_reaction_travels_as_custom_emoji_name_id(fake, harness):
    await harness.send_text("reaction target")
    stored = fake.messages()[CHANNEL]
    assert stored, "text send must store a message"
    message_id = stored[0]["id"]

    await harness.deliver(
        {"reaction": CUSTOM_EMOJI_MENTION, "reaction_target": message_id}
    )
    custom = fake.wait_for_log(
        lambda e: e.get("route") == "add_reaction" and "medrelab" in str(e.get("emoji"))
    )
    entry = await custom
    assert entry is not None, "custom emoji reaction must reach the REST route"
    assert entry["emoji"] == CUSTOM_EMOJI_REST, (
        "the reaction must travel as Discord's name:id REST form, "
        "never the raw <:name:id> mention"
    )
    assert entry["path"] == (
        f"/api/v10/channels/{CHANNEL}/messages/{message_id}"
        f"/reactions/{CUSTOM_EMOJI_REST}/@me"
    )
    assert entry["status"] == 204

    await harness.deliver({"reaction": UNICODE_EMOJI, "reaction_target": message_id})
    unicode_entry = await fake.wait_for_log(
        lambda e: e.get("route") == "add_reaction" and e.get("emoji") == UNICODE_EMOJI
    )
    assert unicode_entry is not None and unicode_entry["status"] == 204

    add = await fake.wait_for_log(
        lambda e: e.get("t") == "MESSAGE_REACTION_ADD"
        and e.get("d", {}).get("emoji", {}).get("name") == "medrelab"
    )
    assert add is not None, "Discord echoes the actor's own reaction add"
    assert add["d"]["emoji"] == {
        "id": CUSTOM_EMOJI_REST.split(":")[1],
        "name": "medrelab",
        "animated": False,
    }
    assert add["d"]["message_id"] == message_id
    reactions = fake.reactions()
    assert reactions[f"{CHANNEL}/{message_id}"][CUSTOM_EMOJI_REST] == [
        fake.bot_user["id"]
    ]


async def test_native_edit_updates_the_store_and_admits_an_edited_event(fake, harness):
    result = await harness.send_text("before edit")
    relay_message_id = result.native_message_id

    await harness.deliver({"edit": relay_message_id, "text": "after edit"})
    patch = await fake.wait_for_log(
        lambda e: e.get("route") == "edit_message"
        and e.get("body", {}).get("content") == "after edit"
    )
    assert patch is not None and patch["status"] == 200
    assert patch["body"]["content"] == "after edit"

    stored = fake.messages()[CHANNEL][0]
    assert stored["content"] == "after edit"
    assert stored["edited_timestamp"] is not None

    update = await fake.wait_for_log(
        lambda e: e.get("t") == "MESSAGE_UPDATE"
        and e.get("d", {}).get("content") == "after edit"
    )
    assert update is not None, "Discord echoes the bot's own edit"
    # The echo is bot-authored, exactly like Discord's, so the adapter must
    # not republish its own edit as a canonical edited event.
    echoed_own = await harness.wait_for(
        lambda: [e for e in harness.admitted if _kind_of(e) == EventKind.MESSAGE_EDITED],
        timeout=0.5,
    )
    assert echoed_own is None

    # A human edit of a human message is the ingress path for native edits.
    human = fake.inject_message(CHANNEL, "human original", author_id="900000000000000401")
    fake.inject_edit(CHANNEL, human["id"], "human edited")
    event = await harness.wait_admitted(EventKind.MESSAGE_EDITED)
    assert event.event_id.startswith(
        f"discord:{ADAPTER_ID}:{CHANNEL}:{human['id']}:edit:"
    )
    assert "human edited" in json.dumps(_payload_of(event))


async def test_native_delete_removes_the_store_and_admits_a_deleted_event(fake, harness):
    result = await harness.send_text("delete target")
    relay_message_id = result.native_message_id

    await harness.deliver({"delete": relay_message_id})
    delete = await fake.wait_for_log(
        lambda e: e.get("route") == "delete_message" and e.get("status") == 204
    )
    assert delete is not None
    assert delete["path"] == f"/api/v10/channels/{CHANNEL}/messages/{relay_message_id}"
    assert fake.messages()[CHANNEL] == []

    dispatch = await fake.wait_for_log(
        lambda e: e.get("t") == "MESSAGE_DELETE"
        and e.get("d", {}).get("id") == relay_message_id
    )
    assert dispatch is not None, "Discord echoes the relay's own delete"
    # The relay's own echo is held against its outstanding claim and never
    # becomes a canonical deleted event.
    suppressed = await harness.wait_for(
        lambda: [e for e in harness.admitted if _kind_of(e) == EventKind.MESSAGE_DELETED],
        timeout=0.5,
    )
    assert suppressed is None

    # A foreign delete is the ingress path for native deletions.
    foreign = fake.inject_message(CHANNEL, "foreign target", author_id="900000000000000402")
    fake.inject_delete(CHANNEL, foreign["id"])
    event = await harness.wait_admitted(EventKind.MESSAGE_DELETED)
    assert event.event_id == f"discord:{ADAPTER_ID}:{CHANNEL}:{foreign['id']}:delete"


async def test_nonce_dedupe_replay_returns_the_same_native_id(fake, harness):
    replay = harness.render({"text": "replayed once"})
    first = await harness.adapter.deliver(replay)
    second = await harness.adapter.deliver(replay)

    assert first.native_message_id
    assert second.native_message_id == first.native_message_id, (
        "the fake must answer a nonce replay with the original message"
    )
    entries = [
        e
        for e in fake.log_entries(kind="rest", route="create_message")
        if e.get("body", {}).get("nonce")
    ]
    assert len(entries) == 2
    assert entries[0]["deduped"] is False
    assert entries[1]["deduped"] is True
    assert entries[0]["message_id"] == entries[1]["message_id"]
    assert len(fake.messages()[CHANNEL]) == 1
    # The adapter's nonce is scoped to the rendered content, so a changed
    # payload under the same plan must mint a fresh message.
    changed = harness.render({"text": "different body"}, event_id=replay.event_id)
    third = await harness.adapter.deliver(changed)
    assert third.native_message_id != first.native_message_id


async def test_injected_ingress_flows_through_the_adapter(fake, harness):
    message = fake.inject_message(CHANNEL, "ingress hello", reply_to=None)
    event = await harness.wait_admitted(EventKind.MESSAGE_TEXT)
    assert event.event_id == f"discord:{ADAPTER_ID}:{CHANNEL}:{message['id']}"

    fake.inject_typing(CHANNEL)
    await harness.wait_for(
        lambda: harness.typing, timeout=10
    )
    signal = harness.typing[-1]
    assert signal.channel_id == CHANNEL

    fake.inject_reaction(
        CHANNEL, message["id"], emoji_name="eyes", user_id="900000000000000401"
    )
    reacted = await harness.wait_admitted(EventKind.MESSAGE_REACTED)
    assert reacted.event_id.startswith(
        f"discord:{ADAPTER_ID}:{CHANNEL}:{message['id']}:react:"
    )


async def test_gateway_reconnects_after_a_forced_drop(fake, harness):
    assert harness.adapter._session.connected
    await fake.close_gateway()
    reconnected = await harness.wait_for(
        lambda: harness.adapter._session.connected, timeout=20
    )
    assert reconnected, "hikari must reconnect to the fake after a drop"
    drops = [
        e
        for e in fake.log_entries(kind="gateway")
        if e.get("event") in ("forced_close", "closed")
    ]
    assert drops, "the drop must be visible in the gateway log"


# ---------------------------------------------------------------------------
# Faults
# ---------------------------------------------------------------------------


async def test_fault_429_surfaces_retry_after_and_consumes_once(fake, harness):
    fake.script_fault(
        "POST", "/api/v10/channels/*/messages", status=429, retry_after=1.0, times=1
    )
    with pytest.raises(AdapterSendError) as excinfo:
        await harness.send_text("rate limited")
    assert excinfo.value.retry_after_seconds == pytest.approx(1.0)

    limited = fake.log_entries(kind="rest", route="create_message")
    assert limited and limited[0]["status"] == 429
    assert limited[0]["fault"]["status"] == 429
    assert fake.messages().get(CHANNEL, []) == []

    # The fault was scripted once; the retry attempt goes through.
    result = await harness.send_text("after the limit")
    assert result.native_message_id
    assert len(fake.messages()[CHANNEL]) == 1


async def test_fault_400_403_404_match_hikari_error_mapping(fake, harness):
    await harness.send_text("fault targets")
    message_id = fake.messages()[CHANNEL][0]["id"]

    fake.script_fault(
        "POST", "/api/v10/channels/*/messages", status=400, times=1
    )
    with pytest.raises(AdapterPermanentError, match="Discord rejected the message"):
        await harness.send_text("bad request")
    bad = fake.log_entries(kind="rest", route="create_message")
    assert bad[-1]["status"] == 400

    fake.script_fault(
        "PATCH", f"/api/v10/channels/{CHANNEL}/messages/*", status=403, times=1
    )
    with pytest.raises(AdapterPermanentError, match="Discord rejected the edit"):
        await harness.deliver({"edit": message_id, "text": "forbidden edit"})
    forbidden = fake.log_entries(kind="rest", route="edit_message")
    assert forbidden[-1]["status"] == 403
    assert fake.messages()[CHANNEL][0]["content"] != "forbidden edit"

    fake.script_fault(
        "DELETE", f"/api/v10/channels/{CHANNEL}/messages/*", status=404, times=1
    )
    # Unknown Message (10008) proves only the target's absence: the adapter
    # reports no delete performed and raises nothing.
    await harness.deliver({"delete": message_id})
    missing = fake.log_entries(kind="rest", route="delete_message")
    assert missing[-1]["status"] == 404
    assert missing[-1]["fault"]["status"] == 404
    assert fake.messages()[CHANNEL], "the scripted 404 must not delete anything"

    # A real Unknown Message answer takes the same adapter path.
    await harness.deliver({"delete": "999999999999999999"})
    gone = fake.log_entries(kind="rest", route="delete_message")
    assert gone[-1]["status"] == 404 and "fault" not in gone[-1]


async def test_fault_timeout_stall_maps_to_unknown_acceptance(fake, harness):
    fake.script_fault(
        "POST", "/api/v10/channels/*/messages", status=0, delay_ms=9000, times=1
    )
    started = time.monotonic()
    with pytest.raises(AdapterPermanentError, match="acceptance is unknown"):
        await harness.send_text("stalled")
    elapsed = time.monotonic() - started
    # The adapter's SEND_TIMEOUT is 8s; the stall must surface through it.
    assert 7.5 <= elapsed < 12
    stalled = fake.log_entries(kind="rest", route="create_message")
    assert stalled and stalled[0]["fault"]["delay_ms"] == 9000
    assert fake.messages().get(CHANNEL, []) == []


# ---------------------------------------------------------------------------
# Standalone mode
# ---------------------------------------------------------------------------


async def test_standalone_process_serves_rest_gateway_and_control():
    ports = {"rest": 18093, "gateway": 18094, "control": 18095}
    process = subprocess.Popen(
        [
            sys.executable,
            str(FAKE_PATH),
            "--host",
            "127.0.0.1",
            "--rest-port",
            str(ports["rest"]),
            "--gateway-port",
            str(ports["gateway"]),
            "--control-port",
            str(ports["control"]),
            "--heartbeat-interval-ms",
            "15000",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    control = f"http://127.0.0.1:{ports['control']}/control"
    try:
        state = await _wait_for_http(f"{control}/state", timeout=15)
        assert state["ready"] is True
        assert state["channels"] == [CHANNEL]
        assert state["gateway_url"] == f"ws://127.0.0.1:{ports['gateway']}"

        fault = _http_json(
            f"{control}/faults",
            data={"method": "POST", "path": "/api/v10/channels/*/messages", "status": 429, "retry_after": 2.0},
        )
        assert "id" in fault
        message = _http_json(
            f"{control}/messages",
            data={"channel_id": CHANNEL, "content": "standalone ingress"},
        )
        assert message["content"] == "standalone ingress"
        log = _http_json(f"{control}/log?kind=dispatch&type=MESSAGE_CREATE")
        assert log["entries"] and log["entries"][0]["d"]["content"] == "standalone ingress"
    finally:
        process.terminate()
        process.wait(timeout=15)
    assert process.returncode == 0, process.stderr.read().decode()


async def test_rest_surface_rejects_routes_outside_the_held_head_surface():
    # The REST port answers only the six routes plus /gateway/bot; a route the
    # adapter never calls (e.g. pins) must be recorded as an unknown route.
    instance = FakeDiscord(
        host="127.0.0.1", rest_port=18096, gateway_port=18097, control_port=18098
    )
    await instance.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", 18096)
        request = (
            f"GET /api/v10/channels/{CHANNEL}/pins HTTP/1.1\r\n"
            "Host: fake\r\n"
            "Authorization: Bot lab-fake-token\r\n"
            "Content-Length: 0\r\n"
            "Connection: close\r\n\r\n"
        )
        writer.write(request.encode())
        await writer.drain()
        payload = await reader.read(-1)
        writer.close()
        assert b"404" in payload.split(b"\r\n", 1)[0]
        unknown = instance.log_entries(
            kind="rest", path_glob=f"/api/v10/channels/{CHANNEL}/pins"
        )
        assert unknown and unknown[0]["route"] == "unknown"
    finally:
        await instance.close()


# ---------------------------------------------------------------------------
# Standalone process helpers
# ---------------------------------------------------------------------------


def _http_json(url: str, data: dict | None = None, timeout: float = 10) -> dict:
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


async def _wait_for_http(url: str, timeout: float = 15) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    last_error: Exception | None = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            return await asyncio.to_thread(_http_json, url)
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            last_error = exc
            await asyncio.sleep(0.1)
    raise AssertionError(f"fake did not come up: {last_error}")
