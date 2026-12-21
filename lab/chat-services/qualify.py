import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import subprocess
import sys
import zipfile
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import aiohttp
import yaml
from irc_support import irc_adapter_config
from medre.config.adapters.matrix_credentials import write_credentials_json
from medre.config.env import apply_env_overrides
from medre.config.loader import load_config
from medre.runtime.builder import RuntimeBuilder
from wire_boundaries import discord_boundary, irc_boundary, telegram_boundary

LAB_ROOT = Path(__file__).resolve().parents[2]
PROVIDERS = {
    "discord": ("hikari", discord_boundary),
    "telegram": ("aiogram", telegram_boundary),
    "irc": ("pydle", irc_boundary),
}
# The attachment cases ride the shared route under the generic attachment
# policy. The 64 KiB per-attachment ceiling keeps the oversize refusal a
# small declaration while the legal transfers move a few kilobytes.
ATTACHMENT_CEILING = 65_536
ATTACHMENT_FILENAME = "qualified.txt"
ATTACHMENT_OVERSIZE_FILENAME = "oversize.txt"
ATTACHMENT_OUTBOUND_FILENAME = "outbound.txt"
ATTACHMENT_CONTENT_TYPE = "text/plain"
MEDIA_MSGTYPES = frozenset({"m.file", "m.image", "m.audio", "m.video"})


def attachment_source_bytes():
    return b"".join(
        f"medre attachment line {index:04d}\n".encode() for index in range(120)
    )


def attachment_oversize_bytes():
    return b"".join(
        f"medre oversize line {index:04d}\n".encode() for index in range(4_000)
    )


def file_event_payloads(database):
    """Read every admitted message.file payload from the campaign store."""
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        rows = connection.execute(
            "SELECT payload FROM canonical_events"
            " WHERE event_kind = 'message.file' ORDER BY rowid"
        ).fetchall()
    return [json.loads(payload) for (payload,) in rows]


async def download_media(session, base, token, mxc):
    # The pinned Synapse serves the authenticated download endpoint only:
    # the legacy unauthenticated download routes answer 404.
    server, media_id = mxc.removeprefix("mxc://").split("/", 1)
    path = f"/_matrix/client/v1/media/download/{quote(server, safe='')}/{media_id}"
    async with session.get(
        f"{base}{path}",
        headers={"Authorization": f"Bearer {token}"},
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"media download returned {response.status}")
        return await response.read()


async def upload_media(session, base, token, data, filename, content_type):
    # The upload rides the same endpoint the released Matrix adapter's SDK
    # posts to, so the campaign observes the identical wire the route uses.
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": content_type,
    }
    async with session.post(
        f"{base}/_matrix/media/v3/upload",
        params={"filename": filename},
        headers=headers,
        data=data,
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"media upload returned {response.status}")
        return (await response.json())["content_uri"]


# The credential environment field each adapter's schema actually carries.
SECRET_FIELD = {
    "discord": "BOT_TOKEN",
    "telegram": "BOT_TOKEN",
    "irc": "SASL_PASSWORD",
}


def installed_selection(wheels):
    names = {"medre", "medre-adapter-matrix", "mindroom-nio"}
    records = {}
    for provider, wheel in wheels.items():
        name = f"medre-adapter-{provider}"
        dist = distribution(name)
        direct = json.loads(dist.read_text("direct_url.json") or "{}")
        with wheel.open("rb") as artifact:
            digest = hashlib.file_digest(artifact, "sha256").hexdigest()
        if direct.get("archive_info", {}).get("hashes", {}).get("sha256") != digest:
            raise ValueError(
                f"install the selected {provider} wheel in the campaign environment"
            )
        module = find_spec(f"medre.adapters.{provider}.adapter")
        installed = Path(dist.locate_file(f"medre/adapters/{provider}/adapter.py"))
        if (
            module is None
            or module.origin is None
            or Path(module.origin).resolve() != installed.resolve()
        ):
            raise ValueError(f"{provider} imports must resolve to the installed wheel")
        records[name] = {"version": dist.version, "wheel_sha256": digest}
        names.add(PROVIDERS[provider][0])
    for name in sorted(names):
        records[name] = {"version": distribution(name).version}
    return records


def check_reverse_receipt(database, provider, expected_message):
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        rows = connection.execute(
            """SELECT status, receipt_kind, confirmation_level, adapter_message_id,
                      attempt_number
                 FROM delivery_receipts WHERE target_adapter = ? ORDER BY sequence""",
            (f"{provider}_bridge",),
        ).fetchall()
    if rows != [("sent", "attempt", "remote_service", expected_message, 1)]:
        raise AssertionError(
            f"{provider} route did not record exactly one confirmed handoff"
        )


async def call(session, base, method, path, *, token=None, body=None, params=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with session.request(
        method,
        f"{base}{path}",
        headers=headers,
        json=body,
        params=params,
        allow_redirects=False,
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"Matrix endpoint {path} returned {response.status}")
        return await response.json()


async def register(session, base, secret, user):
    path = "/_synapse/admin/v1/register"
    nonce = (await call(session, base, "GET", path))["nonce"]
    password = secrets.token_hex(24)
    auth = hmac.new(
        secret.encode(),
        b"\0".join(part.encode() for part in (nonce, user, password, "notadmin")),
        hashlib.sha1,
    ).hexdigest()
    await call(
        session,
        base,
        "POST",
        path,
        body={
            "nonce": nonce,
            "username": user,
            "password": password,
            "admin": False,
            "mac": auth,
        },
    )
    return await call(
        session,
        base,
        "POST",
        "/_matrix/client/v3/login",
        body={"type": "m.login.password", "user": user, "password": password},
    )


async def wait_until(test, *, budget=20):
    async with asyncio.timeout(budget):
        while True:
            if result := await test():
                return result
            await asyncio.sleep(0.2)


async def qualify(session, base, secret, evidence, name, fixture):
    bot = await register(session, base, secret, f"{name}_bridge")
    human = await register(session, base, secret, f"{name}_operator")
    room = (
        await call(
            session,
            base,
            "POST",
            "/_matrix/client/v3/createRoom",
            token=bot["access_token"],
            body={"name": f"{name} qualification", "preset": "public_chat"},
        )
    )["room_id"]
    quoted_room = quote(room, safe="")
    await call(
        session,
        base,
        "POST",
        f"/_matrix/client/v3/join/{quoted_room}",
        token=human["access_token"],
        body={},
    )
    allowlist = "channel_allowlist" if name == "discord" else "chat_allowlist"
    adapter_config = (
        irc_adapter_config(
            server_host=fixture.server_host,
            server_port=fixture.server_port,
            channels=[fixture.address],
            nickname=fixture.nickname,
            sasl_username=fixture.nickname,
        )
        if name == "irc"
        else {allowlist: [fixture.address]}
    )
    config = {
        "runtime": {"name": f"matrix-{name}"},
        "storage": {"backend": "sqlite"},
        "adapters": {
            "matrix": {
                "matrix_bridge": {
                    "homeserver": base,
                    "user_id": bot["user_id"],
                    "room_allowlist": [room],
                    "encryption_mode": "plaintext",
                },
            },
            name: {f"{name}_bridge": adapter_config},
        },
        "routes": {
            f"matrix_{name}": {
                "source_adapters": ["matrix_bridge"],
                "dest_adapters": [f"{name}_bridge"],
                "source_room": room,
                "dest_channel": fixture.address,
                "directionality": "bidirectional",
                "policy": {
                    "allowed_event_types": [
                        "message.created",
                        "message.text",
                        "message.file",
                    ]
                },
            },
        },
        "attachments": {"enabled": True, "max_attachment_bytes": ATTACHMENT_CEILING},
    }

    state = evidence / name
    state.mkdir()
    config_path = state / "bridge.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    if name == "irc":
        # The external credential scan after the run needs the disposable
        # value; the file lives in the 0700 campaign directory like the
        # Synapse registration secret does, and the scan skips it.
        scan_input = evidence / ".irc-scan-secret"
        scan_input.write_text(
            f"{name}\n{fixture.nickname}\n{fixture.token}\n", encoding="utf-8"
        )
        scan_input.chmod(0o600)
    values = {
        "MEDRE_HOME": str(state),
        "XDG_CONFIG_HOME": str(state / "config"),
        f"MEDRE_ADAPTER__{name.upper()}_BRIDGE__{SECRET_FIELD[name]}": fixture.token,
    }

    facts = {}

    async def stop_recorded(runtime, label):
        try:
            await runtime.stop()
        except Exception as exc:
            facts.setdefault("shutdown_errors", []).append(
                {"session": label, "error": f"{type(exc).__name__}: {exc}"}
            )

    async def timeline():
        result = await call(
            session,
            base,
            "GET",
            f"/_matrix/client/v3/rooms/{quoted_room}/messages",
            token=human["access_token"],
            params={"dir": "b", "limit": 50},
        )
        return [
            event["content"]["body"]
            for event in result["chunk"]
            if event["type"] == "m.room.message"
            and event.get("sender") == bot["user_id"]
            and isinstance(event.get("content", {}).get("body"), str)
        ]

    async def seen(marker):
        return any(marker in body for body in await timeline())

    forwarded = f"forward-{name}"
    duplicate = f"duplicate-{name}"
    withheld = f"unlisted-{name}"
    after = f"after-restart-{name}"
    campaign_env = {
        key: value for key, value in os.environ.items() if not key.startswith("MEDRE_")
    }
    with patch.dict(os.environ, campaign_env | values, clear=True):
        write_credentials_json(
            {
                "homeserver": base,
                "user_id": bot["user_id"],
                "access_token": bot["access_token"],
                "device_id": bot["device_id"],
            }
        )
        loaded, _, paths = load_config(config_path)
        loaded = apply_env_overrides(loaded, paths)
        app = RuntimeBuilder(loaded, paths).build()
        await app.start()
        try:
            assert set(app.started_adapter_ids) == {
                "matrix_bridge",
                f"{name}_bridge",
            }, app.adapter_start_errors
            await fixture.ingress(fixture.address, 123, forwarded)
            await wait_until(lambda: seen(forwarded))

            reverse = f"matrix-origin-{name}"
            await call(
                session,
                base,
                "PUT",
                f"/_matrix/client/v3/rooms/{quoted_room}/send/m.room.message/qualification",
                token=human["access_token"],
                body={"msgtype": "m.text", "body": reverse},
            )

            async def receipt_seen():
                return len(fixture.send) == 1 and reverse in fixture.send[0]

            await wait_until(receipt_seen)
        finally:
            await stop_recorded(app, "first")

        reopened = RuntimeBuilder(loaded, paths).build()
        await reopened.start()
        try:
            if getattr(fixture, "resend_duplicate", True):
                await fixture.ingress(fixture.address, 123, duplicate)
            await fixture.ingress(fixture.outside, 124, withheld)
            await fixture.ingress(fixture.address, 125, after)
            await wait_until(lambda: seen(after))
            messages = await timeline()
            assert sum(forwarded in body for body in messages) == 1
            assert all(
                duplicate not in body and withheld not in body for body in messages
            )
            assert len(fixture.send) == 1
            if fixture.acknowledged is not None:

                async def confirmed_offset():
                    return fixture.acknowledged == [201, 202, 203, 204]

                await wait_until(confirmed_offset)
            if getattr(fixture, "reconnect", None) is not None:
                await fixture.reconnect()
                after_reconnect = f"after-reconnect-{name}"
                await fixture.ingress(fixture.address, 126, after_reconnect)
                await wait_until(lambda: seen(after_reconnect))
        finally:
            await stop_recorded(reopened, "restarted")

        check_reverse_receipt(paths.database_path, name, fixture.outbound_id)

        async def qualify_media():
            """Exercise one attachment round trip in each direction.

            Runs in its own runtime session after the strict one-row
            receipt check, because each media delivery writes its own
            receipt rows. The provider → Matrix leg proves bounded
            admission against the fixture's media source: a bounded
            fetch (its count is recorded in the verdict), one retained
            blob whose content ref is the source digest, and the
            media event observed exactly once with those bytes on the
            room's Synapse upload. An oversize declaration admits
            descriptor-only — the stable reason, no content reference, no
            provider-side fetch, no media event. The Matrix → provider leg
            proves the retained bytes reach the counterpart through its
            real upload arm with byte identity and the caption intact.
            """
            source = attachment_source_bytes()
            digest = hashlib.sha256(source).hexdigest()
            oversize = attachment_oversize_bytes()
            fetches = fixture.cdn_fetches if name == "discord" else fixture.file_fetches

            async def media_timeline():
                result = await call(
                    session,
                    base,
                    "GET",
                    f"/_matrix/client/v3/rooms/{quoted_room}/messages",
                    token=human["access_token"],
                    params={"dir": "b", "limit": 50},
                )
                return [
                    event
                    for event in result["chunk"]
                    if event["type"] == "m.room.message"
                    and event.get("sender") == bot["user_id"]
                    and event.get("content", {}).get("msgtype") in MEDIA_MSGTYPES
                ]

            def declared_descriptor(filename):
                """Return the one persisted descriptor for *filename*, or None."""
                for payload in file_event_payloads(paths.database_path):
                    descriptor = payload.get("attachment")
                    if (
                        isinstance(descriptor, dict)
                        and descriptor.get("filename") == filename
                    ):
                        return descriptor
                return None

            runtime = RuntimeBuilder(loaded, paths).build()
            await runtime.start()
            try:
                # The provider's real media arm delivers the source into
                # the room through a bounded fetch and core's retention.
                # The baseline sits before the first ingress so the verdict
                # can record the session's total fetch count.
                fetches_before = len(fetches)
                await fixture.ingress_file(
                    fixture.address,
                    130,
                    filename=ATTACHMENT_FILENAME,
                    content_type=ATTACHMENT_CONTENT_TYPE,
                    data=source,
                )

                async def ingress_event():
                    # The room's media event carries the descriptor filename
                    # beside its attribution-prefixed caption body.
                    matching = [
                        event
                        for event in await media_timeline()
                        if event["content"].get("filename") == ATTACHMENT_FILENAME
                    ]
                    return matching[0] if len(matching) == 1 else None

                event = await wait_until(ingress_event)
                assert event["content"]["info"]["mimetype"] == ATTACHMENT_CONTENT_TYPE
                served = await download_media(
                    session, base, human["access_token"], event["content"]["url"]
                )
                assert hashlib.sha256(served).hexdigest() == digest
                descriptor = declared_descriptor(ATTACHMENT_FILENAME)
                assert descriptor is not None
                assert descriptor["content_ref"] == f"sha256:{digest}"

                # A declaration past the ceiling refuses before any byte
                # moves: descriptor-only admission, no fetch, no media event.
                oversize_fetches_before = len(fetches)
                await fixture.ingress_file(
                    fixture.address,
                    131,
                    filename=ATTACHMENT_OVERSIZE_FILENAME,
                    content_type=ATTACHMENT_CONTENT_TYPE,
                    data=oversize,
                )

                async def refused_descriptor():
                    return declared_descriptor(ATTACHMENT_OVERSIZE_FILENAME)

                refused = await wait_until(refused_descriptor)
                assert refused["unavailable_reason"] == "oversized"
                assert "content_ref" not in refused
                assert len(fetches) == oversize_fetches_before
                assert all(
                    event["content"].get("filename") != ATTACHMENT_OVERSIZE_FILENAME
                    for event in await media_timeline()
                )

                # The reverse leg uploads the retained bytes to the
                # provider's real upload arm and rides the caption through.
                marker = f"outbound-{name}"
                mxc = await upload_media(
                    session,
                    base,
                    human["access_token"],
                    source,
                    ATTACHMENT_OUTBOUND_FILENAME,
                    ATTACHMENT_CONTENT_TYPE,
                )
                await call(
                    session,
                    base,
                    "PUT",
                    f"/_matrix/client/v3/rooms/{quoted_room}/send/m.room.message/attachment-outbound",
                    token=human["access_token"],
                    body={
                        "msgtype": "m.file",
                        "body": marker,
                        "filename": ATTACHMENT_OUTBOUND_FILENAME,
                        "url": mxc,
                        "info": {
                            "mimetype": ATTACHMENT_CONTENT_TYPE,
                            "size": len(source),
                        },
                    },
                )

                def outbound_uploads():
                    # Only accepted uploads: the fixture records the failed
                    # 503 attempt beside the accepted list, never in it.
                    source = fixture.uploads if name == "discord" else fixture.documents
                    return [
                        item
                        for item in source
                        if item.filename == ATTACHMENT_OUTBOUND_FILENAME
                    ]

                async def outbound_seen():
                    delivered = outbound_uploads()
                    if not delivered:
                        return None
                    caption = (
                        delivered[0].content
                        if name == "discord"
                        else delivered[0].caption
                    )
                    assert marker in caption
                    return delivered[0]

                upload = await wait_until(outbound_seen)
                assert hashlib.sha256(upload.data).hexdigest() == digest

                # Exactly-once over the whole media session, rechecked after
                # every leg settled: a duplicate that lands after its leg's
                # observation must fail the case, not slip past the poll.
                # The admitted leg's fetch count is the adapter arm's own
                # behavior; the verdict records it so drift stays visible.
                timeline = await media_timeline()
                admitted = [
                    event
                    for event in timeline
                    if event["content"].get("filename") == ATTACHMENT_FILENAME
                ]
                assert len(admitted) == 1
                assert admitted[0]["event_id"] == event["event_id"]
                assert all(
                    event["content"].get("filename") != ATTACHMENT_OVERSIZE_FILENAME
                    for event in timeline
                )
                assert len(outbound_uploads()) == 1
            finally:
                await stop_recorded(runtime, "media")

            return {
                "source_sha256": digest,
                "matrix_event_id": event["event_id"],
                "content_ref": f"sha256:{digest}",
                "oversize_reason": refused["unavailable_reason"],
                "source_fetches": len(fetches) - fetches_before,
            }

        media_facts = {}
        if getattr(fixture, "ingress_file", None) is not None:
            media_facts = await qualify_media()

        # Relay fidelity at the adapter's ceiling: the adapter relays each
        # body with an attribution prefix and truncates prefix+body to its
        # configured byte ceiling (the rig sets it via max_text_bytes); the
        # server then relays every byte the bridge wrote, untouched. The
        # case asserts exactly that — the expected relayed text is the
        # prefixed body cut to the ceiling — and records separately how
        # many bytes the adapter cut and whether the body itself survived.
        # Runs in its own session AFTER the strict one-row receipt check,
        # because each measured delivery writes another receipt row.
        ceiling = {}
        if name == "irc":
            text_ceiling = adapter_config["max_text_bytes"]
            measured = RuntimeBuilder(loaded, paths).build()
            await measured.start()
            try:
                prefixes = set()
                for length in (400, 440):
                    marker = f"ceiling-{length}-"
                    body = marker + "x" * (length - len(marker))
                    await call(
                        session,
                        base,
                        "PUT",
                        f"/_matrix/client/v3/rooms/{quoted_room}/send/m.room.message/ceiling-{length}",
                        token=human["access_token"],
                        body={"msgtype": "m.text", "body": body},
                    )

                    async def delivered_ceiling():
                        return [
                            entry["text"]
                            for entry in fixture.observed
                            if marker in entry["text"]
                        ]

                    await wait_until(delivered_ceiling)
                    received = (await delivered_ceiling())[-1]
                    prefix = received[: received.index(marker)]
                    prefixes.add(prefix)
                    prefixed = prefix + body
                    truncated = max(0, len(prefixed.encode("utf-8")) - text_ceiling)
                    expected_relayed = (prefixed.encode("utf-8")[:text_ceiling]).decode(
                        "utf-8"
                    )
                    # The server relays what the bridge wrote, byte for byte.
                    assert received == expected_relayed, (
                        f"the relayed text diverges from the adapter's "
                        f"ceiling-truncated write for the {length}-byte body"
                    )
                    body_intact = truncated == 0
                    ceiling[str(length)] = {
                        "matrix_body_bytes": len(body.encode("utf-8")),
                        "received_bytes": len(received.encode("utf-8")),
                        "attribution_prefix": prefix,
                        "adapter_truncated_bytes": truncated,
                        "relayed_intact": received == expected_relayed,
                        "body_bytes_received": len(
                            received[received.index(marker) :].encode("utf-8")
                        ),
                        # At the ceiling the prefix eats into the budget, so
                        # the body itself is shortened by design.
                        "body_intact": body_intact,
                    }
                assert len(prefixes) == 1, prefixes
            finally:
                await stop_recorded(measured, "ceiling")

        bundle = state / "support.zip"
        cmd = [
            sys.executable,
            "-m",
            "medre",
            "support",
            "bundle",
            "--config",
            str(config_path),
            "--output",
            str(bundle),
        ]
        output = subprocess.run(cmd, check=True, capture_output=True).stdout
        with zipfile.ZipFile(bundle) as archive:
            payloads = [
                output,
                *(archive.read(entry) for entry in archive.namelist()),
            ]
        secrets = [
            bot["access_token"].encode("utf-8"),
            human["access_token"].encode("utf-8"),
            fixture.token.encode("utf-8"),
        ]
        if name == "irc":
            secrets.append(
                base64.b64encode(
                    f"\x00{fixture.nickname}\x00{fixture.token}".encode("utf-8")
                )
            )
        for token in secrets:
            assert all(token not in payload for payload in payloads)
    checks = [
        "bidirectional_text",
        "native_handoff_receipt",
        "unlisted_destination",
        "restart_deduplication",
    ]
    if getattr(fixture, "reconnect", None) is not None:
        checks.append("bounded_reconnect")
    checks.append("support_bundle_redaction")
    if media_facts:
        checks.extend(
            [
                "attachment_ingress_bytes",
                "attachment_oversize_refusal",
                "attachment_outbound_bytes",
            ]
        )
    result = {
        "verdict": "pass",
        "checks": checks,
    }
    if ceiling:
        result["relay_ceiling"] = ceiling
    if media_facts:
        result["attachment_media"] = media_facts
    if facts:
        result.update(facts)
    return result


async def qualify_selection(
    base, secret, evidence, selection, results, irc_settings, packages
):
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=10)
    ) as session:

        async def ready():
            try:
                return bool(
                    await call(session, base, "GET", "/_matrix/client/versions")
                )
            except (aiohttp.ClientError, OSError, RuntimeError):
                return False

        await wait_until(ready, budget=30)
        for name in selection:
            _, boundary = PROVIDERS[name]
            if name == "irc":
                settings = irc_settings
            elif name == "telegram":
                settings = {
                    "adapter_version": packages["medre-adapter-telegram"]["version"]
                }
            else:
                settings = {}
            async with boundary(**settings) as fixture:
                results[name] = {"verdict": "failed"}
                results[name] = await qualify(
                    session, base, secret, evidence, name, fixture
                )
                print(f"{name}: PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(
        description="Qualify chat adapters against a local Synapse"
    )
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--discord-wheel", type=Path)
    parser.add_argument("--telegram-wheel", type=Path)
    parser.add_argument("--irc-wheel", type=Path)
    parser.add_argument("--matrix-port", required=True, type=int)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--irc-host", default="127.0.0.1")
    parser.add_argument("--irc-port", type=int)
    parser.add_argument("--irc-oper", default="admin")
    parser.add_argument("--irc-oper-password")
    parser.add_argument("--image-id-irc", dest="image_id_irc")
    args = parser.parse_args()
    wheels = {
        name: value for name in PROVIDERS if (value := getattr(args, f"{name}_wheel"))
    }
    if not wheels:
        parser.error("select at least one candidate wheel")
    if not 1 <= args.matrix_port <= 65535:
        parser.error("Matrix port is outside its allowed range")
    irc_settings = {}
    if "irc" in wheels:
        if not args.irc_port or not 1 <= args.irc_port <= 65535:
            parser.error("the IRC case requires an --irc-port inside its range")
        if not args.irc_oper_password:
            parser.error("the IRC case requires the --irc-oper-password")
        if not args.image_id_irc:
            parser.error("the IRC case requires the --image-id-irc digest")
        irc_settings = {
            "host": args.irc_host,
            "port": args.irc_port,
            "oper_name": args.irc_oper,
            "oper_password": args.irc_oper_password,
        }
    secret = sys.stdin.readline().strip()
    if not secret:
        parser.error(
            "the disposable Synapse registration secret must be supplied on stdin"
        )

    document = {
        "qualification": "loopback_chat_services",
        "lab_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=LAB_ROOT,
            text=True,
        ).strip(),
        "runner_sha256": {
            name: hashlib.sha256(
                (Path(__file__).parent / name).read_bytes()
            ).hexdigest()
            for name in (
                "qualify.sh",
                "qualify.py",
                "wire_boundaries.py",
                "media_contract.py",
                "telegram_contract.py",
                "irc_support.py",
            )
        },
        "image_id": args.image_id,
        "image_id_irc": args.image_id_irc,
        "log_level": os.environ.get(
            "MEDRE_CHAT_QUALIFICATION_LOGLEVEL", "WARNING"
        ).upper(),
        "packages": {},
        "cases": {name: {"verdict": "not_run"} for name in wheels},
        "verdict": "failed",
    }
    try:
        if not __debug__:
            raise RuntimeError(
                "qualification requires assertions; disable Python optimization"
            )
        document["packages"] = installed_selection(wheels)
        asyncio.run(
            qualify_selection(
                f"http://127.0.0.1:{args.matrix_port}",
                secret,
                args.evidence_dir,
                wheels,
                document["cases"],
                irc_settings,
                document["packages"],
            )
        )
        document["verdict"] = "pass"
    finally:
        with (args.evidence_dir / "verdict.json").open("x", encoding="utf-8") as output:
            json.dump(document, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    level_name = os.environ.get("MEDRE_CHAT_QUALIFICATION_LOGLEVEL", "WARNING")
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.WARNING),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    main()
