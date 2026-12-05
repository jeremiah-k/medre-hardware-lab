import argparse
import asyncio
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


def installed_selection(wheels):
    names = {"medre", "medre-adapter-matrix"}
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
                "policy": {"allowed_event_types": ["message.created", "message.text"]},
            },
        },
    }

    state = evidence / name
    state.mkdir()
    config_path = state / "bridge.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    values = {
        "MEDRE_HOME": str(state),
        "XDG_CONFIG_HOME": str(state / "config"),
        f"MEDRE_ADAPTER__{name.upper()}_BRIDGE__BOT_TOKEN": fixture.token,
        **(
            {
                f"MEDRE_ADAPTER__{name.upper()}_BRIDGE__SASL_PASSWORD": fixture.token,
                f"MEDRE_ADAPTER__{name.upper()}_BRIDGE__NICKNAME": fixture.nickname,
            }
            if name == "irc"
            else {}
        ),
    }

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
            await app.stop()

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
            await reopened.stop()

        check_reverse_receipt(paths.database_path, name, fixture.outbound_id)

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
            evidence = [output, *(archive.read(entry) for entry in archive.namelist())]
        for token in (bot["access_token"], human["access_token"], fixture.token):
            assert all(token.encode() not in payload for payload in evidence)
    checks = [
        "bidirectional_text",
        "native_handoff_receipt",
        "unlisted_destination",
        "restart_deduplication",
    ]
    if getattr(fixture, "reconnect", None) is not None:
        checks.append("bounded_reconnect")
    checks.append("support_bundle_redaction")
    return {
        "verdict": "pass",
        "checks": checks,
    }


async def qualify_selection(base, secret, evidence, selection, results, irc_settings):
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
            settings = irc_settings if name == "irc" else {}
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
    parser.add_argument("--irc-container")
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
        if not args.irc_container:
            parser.error("the IRC case requires the --irc-container name")
        if not args.image_id_irc:
            parser.error("the IRC case requires the --image-id-irc digest")
        irc_settings = {
            "host": args.irc_host,
            "port": args.irc_port,
            "container": args.irc_container,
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
                "irc_support.py",
            )
        },
        "image_id": args.image_id,
        "image_id_irc": args.image_id_irc,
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
            )
        )
        document["verdict"] = "pass"
    finally:
        with (args.evidence_dir / "verdict.json").open("x", encoding="utf-8") as output:
            json.dump(document, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    main()
