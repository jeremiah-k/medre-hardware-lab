"""Qualify the matrix-xmpp attachment route against a disposable prosody.

The route under qualification is the real medre runtime (matrix + xmpp
adapters) against a disposable Synapse and a disposable Prosody 13.0
server: STARTTLS with a runtime CA, runtime-registered accounts, a real
MUC, and the server's own HTTP file-share service as the XEP-0363
counterpart. Five cases: text both ways over MUC and over a direct peer,
an inbound attachment (counterpart uploads, the route fetches and lands
matrix media with byte identity), an outbound attachment (matrix media
uploads through XEP-0363, the counterpart fetches with byte identity,
and the reverse receipt is checked on the branch the room's advertised
stanza-id support decides), and the corrected negative SSRF case: the
allowlist admits only ``127.0.0.1``, so a slot URL rewritten to
``http://localhost:<port>/...`` — a bare hostname that resolves to
loopback — must admit the descriptor, refuse the fetch at resolution,
and land as a descriptor-only ``fetch_exhausted`` event.

The shared Synapse/Matrix plumbing (registration, calls, wait loops) is
imported from the chat-services campaign under a distinct module name
instead of copied; the installed-wheel selection is a local adaptation
because the provider map differs.
"""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import zipfile
from importlib.metadata import distribution
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import aiohttp
import yaml
from medre.config.adapters.matrix_credentials import write_credentials_json
from medre.config.env import apply_env_overrides
from medre.config.loader import load_config
from medre.runtime.builder import RuntimeBuilder

LAB_ROOT = Path(__file__).resolve().parents[2]
CHAT_SERVICES = LAB_ROOT / "lab" / "chat-services"
if str(CHAT_SERVICES) not in sys.path:
    sys.path.insert(0, str(CHAT_SERVICES))

from prosody_support import (  # noqa: E402
    ALLOWED_ATTACHMENT_HOST,
    LAB_DOMAIN,
    LAB_MUC_DOMAIN,
    build_bridge_config,
    rewrite_upload_host,
    slot_url_hosts,
    xmpp_adapter_config,
)

# The chat-services campaign owns the Synapse registration and call
# plumbing; load it under a distinct module name so the two runners can
# coexist on one sys.path.
_cs_spec = spec_from_file_location(
    "chat_services_qualify", CHAT_SERVICES / "qualify.py"
)
cs = module_from_spec(_cs_spec)
_cs_spec.loader.exec_module(cs)

BRIDGE_USER = "medre_xmpp_qual"
PEER_USER = "medre_peer_qual"
HUMAN_USER = "medre_xmpp_human"
BRIDGE_NICKNAME = "medre"
PEER_NICKNAME = "counterpart"
MUC_ROOM_LOCALPART = "medre-qual"
INBOUND_FILENAME = "medre-proof-in.bin"
OUTBOUND_FILENAME = "medre-proof-out.bin"
DIRECT_FILENAME = "medre-proof-direct.bin"
REFUSED_FILENAME = "medre-proof-refused.bin"
CASES = (
    "text_muc",
    "text_direct",
    "attachment_inbound",
    "attachment_outbound",
    "ssrf_refused",
)
#: The negative case's settle window: the stored refusal is terminal
#: (the adapter admits the unavailable descriptor in one awaited write
#: with no retry budget), so the re-read below only closes the gap a
#: late downstream write would otherwise escape through.
MEDIA_SETTLE_SECONDS = 3.0


def installed_selection(xmpp_wheel):
    """Record the installed candidate and its resolved runtime versions.

    A local adaptation of the chat-services helper (convergence debt:
    its provider map is discord/telegram/irc), so the selected xmpp
    wheel is verified against its installed distribution the same way.
    """
    dist = distribution("medre-adapter-xmpp")
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    with xmpp_wheel.open("rb") as artifact:
        digest = hashlib.file_digest(artifact, "sha256").hexdigest()
    if direct.get("archive_info", {}).get("hashes", {}).get("sha256") != digest:
        raise ValueError("install the selected xmpp wheel in the campaign environment")
    module = find_spec("medre.adapters.xmpp.adapter")
    installed = Path(dist.locate_file("medre/adapters/xmpp/adapter.py"))
    if (
        module is None
        or module.origin is None
        or Path(module.origin).resolve() != installed.resolve()
    ):
        raise ValueError("xmpp imports must resolve to the installed wheel")
    records = {"medre-adapter-xmpp": {"version": dist.version, "wheel_sha256": digest}}
    for name in sorted(
        {"medre", "medre-adapter-matrix", "mindroom-nio", "slixmpp", "aiohttp"}
    ):
        records[name] = {"version": distribution(name).version}
    return records


def message_file_descriptors(database):
    """Every message.file event the store holds, with its descriptor."""
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        rows = connection.execute("""SELECT event_id, source_channel_id, payload
                 FROM canonical_events WHERE event_kind = 'message.file'
                 ORDER BY created_at""").fetchall()
    return [
        (event_id, channel, json.loads(payload).get("attachment"))
        for event_id, channel, payload in rows
    ]


def retained_blob_digests(database):
    """SHA-256 of every retained attachment blob in the store."""
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        rows = connection.execute("SELECT data FROM attachment_blobs").fetchall()
    return {hashlib.sha256(data).hexdigest() for (data,) in rows}


def xmpp_receipt_rows(database):
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        return connection.execute(
            """SELECT status, receipt_kind, confirmation_level, adapter_message_id,
                      attempt_number
                 FROM delivery_receipts WHERE target_adapter = 'xmpp_bridge'
                 ORDER BY sequence"""
        ).fetchall()


async def media_upload(session, base, token, data, filename):
    async with session.post(
        f"{base}/_matrix/media/v3/upload",
        params={"filename": filename},
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
        },
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"media upload returned {response.status}")
        return (await response.json())["content_uri"]


async def media_download(session, base, token, mxc):
    # The pinned Synapse serves the authenticated download endpoint only:
    # the legacy unauthenticated routes answer 404, and reading the case
    # bytes through one would let a misconfigured server pass byte
    # identity without the admission path the route actually uses.
    server, _, media_id = mxc.removeprefix("mxc://").partition("/")
    path = f"/_matrix/client/v1/media/download/{quote(server, safe='')}/{media_id}"
    async with session.get(
        f"{base}{path}", headers={"Authorization": f"Bearer {token}"}
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"media download returned {response.status}")
        return await response.read()


async def qualify(session, base, secret, evidence, args, document):
    from counterpart import Counterpart

    bridge_jid = f"{BRIDGE_USER}@{LAB_DOMAIN}"
    peer_jid = f"{PEER_USER}@{LAB_DOMAIN}"
    muc_jid = f"{MUC_ROOM_LOCALPART}@{LAB_MUC_DOMAIN}"
    bridge_password = os.environ["MEDRE_XMPP_BRIDGE_PASSWORD"]
    peer_password = os.environ["MEDRE_XMPP_PEER_PASSWORD"]

    bot = await cs.register(session, base, secret, BRIDGE_USER)
    human = await cs.register(session, base, secret, HUMAN_USER)
    room_ids = {}
    for name, room_name in (
        ("muc", "xmpp muc qualification"),
        ("direct", "xmpp direct qualification"),
    ):
        room_ids[name] = (
            await cs.call(
                session,
                base,
                "POST",
                "/_matrix/client/v3/createRoom",
                token=bot["access_token"],
                body={"name": room_name, "preset": "public_chat"},
            )
        )["room_id"]
    for room_id in room_ids.values():
        await cs.call(
            session,
            base,
            "POST",
            f"/_matrix/client/v3/join/{quote(room_id, safe='')}",
            token=human["access_token"],
            body={},
        )

    xmpp_section = xmpp_adapter_config(
        server_host="127.0.0.1",
        server_port=args.c2s_port,
        jid=bridge_jid,
        rooms=(muc_jid,),
        peers=(peer_jid,),
        nickname=BRIDGE_NICKNAME,
        allowed_attachment_hosts=(ALLOWED_ATTACHMENT_HOST,),
    )
    config = build_bridge_config(
        homeserver=base,
        bridge_user_id=bot["user_id"],
        muc_room_id=room_ids["muc"],
        direct_room_id=room_ids["direct"],
        xmpp_adapter=xmpp_section,
        muc_room_jid=muc_jid,
        direct_peer_jid=peer_jid,
    )

    state = evidence / "route"
    state.mkdir()
    config_path = state / "bridge.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    values = {
        "MEDRE_HOME": str(state),
        "XDG_CONFIG_HOME": str(state / "config"),
        "MEDRE_ADAPTER__XMPP_BRIDGE__PASSWORD": bridge_password,
    }
    campaign_env = {
        key: value for key, value in os.environ.items() if not key.startswith("MEDRE_")
    }
    peer = Counterpart(
        jid=peer_jid,
        password=peer_password,
        host="127.0.0.1",
        port=args.c2s_port,
        nickname=PEER_NICKNAME,
    )
    facts = {}
    marker = secrets.token_hex(4)
    payload = {
        "inbound": secrets.token_bytes(64_000 + len(marker)),
        "outbound_muc": secrets.token_bytes(48_000 + len(marker)),
        "outbound_direct": secrets.token_bytes(32_000 + len(marker)),
        "refused": secrets.token_bytes(16_000 + len(marker)),
    }
    document["content_sha256"] = {
        name: hashlib.sha256(data).hexdigest() for name, data in payload.items()
    }

    async def stop_recorded(runtime, label):
        try:
            await runtime.stop()
        except Exception as exc:
            facts.setdefault("shutdown_errors", []).append(
                {"session": label, "error": f"{type(exc).__name__}: {exc}"}
            )

    async def timeline(room_id):
        result = await cs.call(
            session,
            base,
            "GET",
            f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/messages",
            token=human["access_token"],
            params={"dir": "b", "limit": 50},
        )
        return [
            event
            for event in result["chunk"]
            if event["type"] == "m.room.message"
            and event.get("sender") == bot["user_id"]
            and isinstance(event.get("content", {}).get("body"), str)
        ]

    async def media_events(room_id):
        return [
            event
            for event in await timeline(room_id)
            if event["content"].get("msgtype") in {"m.file", "m.image"}
        ]

    def room_media_url(event):
        return event["content"].get("url")

    cases = document["cases"]

    async def run_case(name, body):
        cases[name] = {"verdict": "failed"}
        await body()
        cases[name] = {**cases[name], "verdict": "pass"}
        print(f"{name}: PASS", flush=True)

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
                "xmpp_bridge",
            }, app.adapter_start_errors
            await peer.start()
            await peer.join_muc(muc_jid)
            muc_features = await peer.room_features(muc_jid)
            document["muc_features"] = sorted(muc_features)
            # Prosody 13.0 ships no stanza-id module; the receipt branch
            # is decided by what the room actually advertises, exactly as
            # the design specifies.
            stanza_id_advertised = "urn:xmpp:sid:0" in muc_features
            document["receipt_branch"] = (
                "muc_stanza_id" if stanza_id_advertised else "direct_peer"
            )

            async def receipts(count):
                return len(xmpp_receipt_rows(paths.database_path)) >= count

            # Case 1: text over the MUC, both directions.
            async def text_muc():
                forwarded = f"forward-muc-{marker}"
                await peer.send_body(muc_jid, forwarded, mtype="groupchat")

                async def forwarded_seen():
                    events = await timeline(room_ids["muc"])
                    return any(
                        forwarded in event["content"]["body"] for event in events
                    )

                await cs.wait_until(forwarded_seen, budget=30)
                reverse = f"matrix-muc-{marker}"
                await cs.call(
                    session,
                    base,
                    "PUT",
                    f"/_matrix/client/v3/rooms/{quote(room_ids['muc'], safe='')}"
                    f"/send/m.room.message/{reverse}",
                    token=human["access_token"],
                    body={"msgtype": "m.text", "body": reverse},
                )

                def muc_reverse_seen(entry):
                    return bool(
                        entry["type"] == "groupchat"
                        and entry["bare"] == muc_jid
                        and entry["body"]
                        and reverse in entry["body"]
                    )

                await peer.wait_for(muc_reverse_seen, budget=30)
                await cs.wait_until(lambda: receipts(1), budget=30)
                rows = xmpp_receipt_rows(paths.database_path)
                assert rows[0][:3] == ("sent", "attempt", "local_transport"), rows[0]
                assert rows[0][4] == 1, rows[0]
                if stanza_id_advertised:
                    entries = [
                        entry
                        for entry in peer.received
                        if entry["type"] == "groupchat"
                        and entry["bare"] == muc_jid
                        and entry["body"]
                        and reverse in entry["body"]
                    ]
                    expected_id = entries[0]["stanza_ids"][0]
                    assert rows[0][3] == expected_id, (rows[0], expected_id)
                else:
                    # Without room-advertised stanza ids the adapter can
                    # claim no provider-acceptance id for the room.
                    assert rows[0][3] is None, rows[0]

            await run_case("text_muc", text_muc)

            # Case 2: text over the direct peer, both directions.
            async def text_direct():
                forwarded = f"forward-direct-{marker}"
                await peer.send_body(bridge_jid, forwarded, mtype="chat")

                async def forwarded_seen():
                    events = await timeline(room_ids["direct"])
                    return any(
                        forwarded in event["content"]["body"] for event in events
                    )

                await cs.wait_until(forwarded_seen, budget=30)
                reverse = f"matrix-direct-{marker}"
                await cs.call(
                    session,
                    base,
                    "PUT",
                    f"/_matrix/client/v3/rooms/{quote(room_ids['direct'], safe='')}"
                    f"/send/m.room.message/{reverse}",
                    token=human["access_token"],
                    body={"msgtype": "m.text", "body": reverse},
                )

                def direct_reverse_seen(entry):
                    return bool(
                        entry["type"] == "chat"
                        and entry["bare"] == bridge_jid
                        and entry["body"]
                        and reverse in entry["body"]
                    )

                await peer.wait_for(direct_reverse_seen, budget=30)
                await cs.wait_until(lambda: receipts(2), budget=30)
                rows = xmpp_receipt_rows(paths.database_path)
                # Direct sends always carry the adapter's native id: the
                # transport accepted the stanza for this peer.
                assert rows[1] == ("sent", "attempt", "local_transport", rows[1][3], 1)
                assert rows[1][3], rows[1]

            await run_case("text_direct", text_direct)

            # Case 3: inbound attachment — the counterpart uploads through
            # the server's own file-share service, the route fetches under
            # the allowlist knob, and matrix lands media with the same bytes.
            async def attachment_inbound():
                data = payload["inbound"]
                slot = await peer.request_upload_slot(
                    INBOUND_FILENAME, len(data), "application/octet-stream"
                )
                slot_url_hosts(slot["get"], slot["put"])
                await peer.put_upload(slot, data)
                await peer.send_oob(muc_jid, slot["get"], mtype="groupchat")

                async def matrix_media_landed():
                    events = await media_events(room_ids["muc"])
                    return any(room_media_url(event) for event in events)

                await cs.wait_until(matrix_media_landed, budget=40)
                events = await media_events(room_ids["muc"])
                assert len(events) == 1, events
                content = events[0]["content"]
                assert content["msgtype"] == "m.file", content
                downloaded = await media_download(
                    session, base, human["access_token"], room_media_url(events[0])
                )
                assert downloaded == data, "inbound media diverged from the upload"
                digests = retained_blob_digests(paths.database_path)
                assert hashlib.sha256(data).hexdigest() in digests
                descriptors = message_file_descriptors(paths.database_path)
                retained = [
                    d
                    for _, _, d in descriptors
                    if isinstance(d, dict) and d.get("filename") == INBOUND_FILENAME
                ]
                assert retained and retained[0].get("content_ref"), descriptors
                cases["attachment_inbound"].update(
                    {"bytes": len(data), "matrix_msgtype": content["msgtype"]}
                )

            await run_case("attachment_inbound", attachment_inbound)

            # Case 4: outbound attachment — matrix media uploads through
            # XEP-0363 on both routes; the counterpart fetches and the
            # bytes must be identical. The receipt leg rides the branch
            # the room's advertised stanza-id support decided.
            async def attachment_outbound():
                async def outbound_leg(room_name, filename, data, expected_rows):
                    mxc = await media_upload(
                        session, base, human["access_token"], data, filename
                    )
                    await cs.call(
                        session,
                        base,
                        "PUT",
                        f"/_matrix/client/v3/rooms/{quote(room_ids[room_name], safe='')}"
                        f"/send/m.room.message/{filename}-{marker}",
                        token=human["access_token"],
                        body={
                            "msgtype": "m.file",
                            "body": filename,
                            "url": mxc,
                            "info": {
                                "mimetype": "application/octet-stream",
                                "size": len(data),
                            },
                        },
                    )

                    def oob_received(entry):
                        return bool(
                            entry["oob_url"] and filename in (entry["body"] or "")
                        )

                    await peer.wait_for(oob_received, budget=40)
                    entries = [
                        entry
                        for entry in peer.received
                        if entry["oob_url"] and filename in (entry["body"] or "")
                    ]
                    fetched = await peer.fetch_bytes(entries[-1]["oob_url"])
                    assert fetched == data, "outbound media diverged at the peer"
                    await cs.wait_until(lambda: receipts(expected_rows), budget=30)
                    return entries[-1]

                entry_muc = await outbound_leg(
                    "muc", OUTBOUND_FILENAME, payload["outbound_muc"], 3
                )
                rows = xmpp_receipt_rows(paths.database_path)
                assert rows[2][:3] == ("sent", "attempt", "local_transport"), rows[2]
                assert rows[2][4] == 1, rows[2]
                if stanza_id_advertised:
                    assert rows[2][3] == entry_muc["stanza_ids"][0], (
                        rows[2],
                        entry_muc,
                    )
                else:
                    assert rows[2][3] is None, rows[2]
                await outbound_leg(
                    "direct", DIRECT_FILENAME, payload["outbound_direct"], 4
                )
                rows = xmpp_receipt_rows(paths.database_path)
                # The direct peer always yields a native id, so the
                # reverse receipt proves the handoff even when the room
                # cannot attest stanza ids.
                assert rows[3] == ("sent", "attempt", "local_transport", rows[3][3], 1)
                assert rows[3][3], rows[3]
                cases["attachment_outbound"].update(
                    {"receipt_branch": document["receipt_branch"]}
                )

            await run_case("attachment_outbound", attachment_outbound)

            # Case 5: the corrected negative SSRF shape. The allowlist
            # carries the loopback upload host only; the stanza carries a
            # slot URL rewritten to a bare hostname that also resolves to
            # loopback but is not on the allowlist. Decode admits the
            # descriptor, the fetch refuses at resolution, and the event
            # lands descriptor-only with fetch_exhausted.
            async def ssrf_refused():
                data = payload["refused"]
                slot = await peer.request_upload_slot(
                    REFUSED_FILENAME, len(data), "application/octet-stream"
                )
                slot_url_hosts(slot["get"], slot["put"])
                await peer.put_upload(slot, data)
                lookalike = rewrite_upload_host(slot["get"], "localhost")
                assert lookalike != slot["get"]
                await peer.send_oob(muc_jid, lookalike, mtype="groupchat")

                async def refused_descriptor():
                    return any(
                        isinstance(descriptor, dict)
                        and descriptor.get("unavailable_reason") == "fetch_exhausted"
                        and descriptor.get("filename") == REFUSED_FILENAME
                        for _, _, descriptor in message_file_descriptors(
                            paths.database_path
                        )
                    )

                await cs.wait_until(refused_descriptor, budget=30)
                descriptors = message_file_descriptors(paths.database_path)
                refused = [
                    (event_id, descriptor)
                    for event_id, _, descriptor in descriptors
                    if isinstance(descriptor, dict)
                    and descriptor.get("unavailable_reason") == "fetch_exhausted"
                ]
                assert len(refused) == 1, refused
                event_id, descriptor = refused[0]
                assert descriptor.get("content_ref") is None, descriptor
                # No bytes: the refusal kept the content out of the store.
                assert hashlib.sha256(data).hexdigest() not in retained_blob_digests(
                    paths.database_path
                )
                # And the route never delivered media for it: matrix shows
                # exactly the inbound case's file event and nothing more.
                events = await media_events(room_ids["muc"])
                assert len(events) == 1, events
                await asyncio.sleep(MEDIA_SETTLE_SECONDS)
                # Identity, not dict equality: the timeline re-read carries
                # per-request delivery metadata that changes between reads.
                recheck = await media_events(room_ids["muc"])
                assert [event["event_id"] for event in recheck] == [
                    event["event_id"] for event in events
                ], (recheck, events)
                with sqlite3.connect(
                    f"{paths.database_path.as_uri()}?mode=ro", uri=True
                ) as connection:
                    associated = connection.execute(
                        "SELECT 1 FROM event_attachment_associations WHERE event_id = ?",
                        (event_id,),
                    ).fetchone()
                assert associated is None
                # Control: a plain client without the guard downloads the
                # same rewritten URL byte-identically, so the recorded
                # fetch_exhausted can only be the guard's decision, not a
                # dead or mismatched source. The adapter's transfer layer
                # records no host-specific refusal code — every refusal is
                # fetch_exhausted — so downloadability is the case's
                # discriminator.
                assert await peer.fetch_bytes(lookalike) == data
                cases["ssrf_refused"].update({"url_host": "localhost"})

            await run_case("ssrf_refused", ssrf_refused)
        finally:
            await stop_recorded(app, "campaign")
            await peer.stop()

        # The support bundle must carry none of the credentials the
        # campaign generated: both matrix tokens and both XMPP passwords.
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
        for token in (
            bot["access_token"].encode("utf-8"),
            human["access_token"].encode("utf-8"),
            bridge_password.encode("utf-8"),
            peer_password.encode("utf-8"),
        ):
            assert all(token not in payload for payload in payloads)
    cases["support_bundle_redaction"] = {"verdict": "pass"}
    if facts:
        document.update(facts)


def main():
    parser = argparse.ArgumentParser(
        description="Qualify the matrix-xmpp route against a local prosody"
    )
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--matrix-port", required=True, type=int)
    parser.add_argument("--prosody-port", required=True, type=int)
    parser.add_argument("--c2s-port", required=True, type=int)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--image-id-prosody", required=True)
    parser.add_argument("--xmpp-wheel", required=True, type=Path)
    args = parser.parse_args()
    if not 1 <= args.matrix_port <= 65535:
        parser.error("Matrix port is outside its allowed range")
    if not 1 <= args.prosody_port <= 65535:
        parser.error("the prosody upload port is outside its allowed range")
    if not 1 <= args.c2s_port <= 65535:
        parser.error("the prosody c2s port is outside its allowed range")
    if not args.xmpp_wheel.is_file():
        parser.error("the --xmpp-wheel path does not exist")
    secret = sys.stdin.readline().strip()
    if not secret:
        parser.error(
            "the disposable Synapse registration secret must be supplied on stdin"
        )

    document = {
        "qualification": "loopback_xmpp_route",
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
                "counterpart.py",
                "prosody_support.py",
            )
        },
        "image_id": args.image_id,
        "image_id_prosody": args.image_id_prosody,
        "upload_host": ALLOWED_ATTACHMENT_HOST,
        "upload_port": args.prosody_port,
        "packages": {},
        "cases": {name: {"verdict": "not_run"} for name in CASES},
        "verdict": "failed",
    }
    try:
        if not __debug__:
            raise RuntimeError(
                "qualification requires assertions; disable Python optimization"
            )
        document["packages"] = installed_selection(args.xmpp_wheel)
        asyncio.run(_run(document, args, secret))
        document["verdict"] = "pass"
    finally:
        with (args.evidence_dir / "verdict.json").open("x", encoding="utf-8") as output:
            json.dump(document, output, indent=2)
            output.write("\n")


async def _run(document, args, secret):
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30)
    ) as session:

        async def ready():
            try:
                return bool(
                    await cs.call(
                        session,
                        f"http://127.0.0.1:{args.matrix_port}",
                        "GET",
                        "/_matrix/client/versions",
                    )
                )
            except (aiohttp.ClientError, OSError, RuntimeError):
                return False

        await cs.wait_until(ready, budget=30)
        await qualify(
            session,
            f"http://127.0.0.1:{args.matrix_port}",
            secret,
            args.evidence_dir,
            args,
            document,
        )


if __name__ == "__main__":
    level_name = os.environ.get("MEDRE_XMPP_QUALIFICATION_LOGLEVEL", "WARNING")
    import logging

    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.WARNING),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    main()
