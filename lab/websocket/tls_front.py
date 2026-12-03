#!/usr/bin/env python3
"""TLS-terminating TCP splice for the WebSocket qualification profile.

Terminates TLS with the lab's own certificate (issued by the lab's
self-signed CA) and splices every decrypted byte, unchanged, to the
plain meshtasticd PhoneAPI listener. It is deliberately protocol-blind:
the WebSocket upgrade, the frames and the close codes all pass through
untouched, so a client that verifies the front's certificate against the
lab CA is talking to the radio's WebSocket endpoint exactly as it would
over a real wss:// radio URL -- only the certificate chain is lab-owned.

Not a WebSocket client and not a Meshtastic client: it never originates
frames, so it cannot occupy or release the radio's single WebSocket slot.
That slot belongs to whichever client the scenario connects.

Bounded: every splice has an idle timeout, and a failed upstream connect
closes the client connection immediately.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import ssl

LOGGER = logging.getLogger("ws-tls-front")

DEFAULT_IDLE_TIMEOUT = 900.0


def build_ssl_context(certfile: str, keyfile: str) -> ssl.SSLContext:
    """A server-side context that fails closed on a missing or unusable pair."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return context


async def splice(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream_reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
    idle_timeout: float,
) -> None:
    """Move bytes both directions until either side closes or idles out."""
    peer = client_writer.get_extra_info("peername")

    async def pump(
        source: asyncio.StreamReader,
        sink: asyncio.StreamWriter,
    ) -> None:
        try:
            while True:
                chunk = await asyncio.wait_for(source.read(65536), idle_timeout)
                if not chunk:
                    return
                sink.write(chunk)
                await sink.drain()
        except (TimeoutError, ConnectionError):
            return

    try:
        await asyncio.gather(
            pump(client_reader, upstream_writer),
            pump(upstream_reader, client_writer),
        )
    finally:
        for writer in (upstream_writer, client_writer):
            with contextlib.suppress(ConnectionError):
                writer.close()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), 5)
        LOGGER.info("splice closed for %s", peer)


async def handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream_host: str,
    upstream_port: int,
    idle_timeout: float,
) -> None:
    peer = client_writer.get_extra_info("peername")
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_connection(upstream_host, upstream_port), 10
        )
    except (TimeoutError, OSError) as exc:
        LOGGER.warning(
            "upstream %s:%s unreachable for %s: %s",
            upstream_host,
            upstream_port,
            peer,
            exc,
        )
        client_writer.close()
        with contextlib.suppress(ConnectionError):
            await client_writer.wait_closed()
        return
    await splice(
        client_reader, client_writer, upstream_reader, upstream_writer, idle_timeout
    )


async def run(args: argparse.Namespace) -> None:
    context = build_ssl_context(args.cert, args.key)
    server = await asyncio.start_server(
        lambda reader, writer: handle_client(
            reader, writer, args.upstream_host, args.upstream_port, args.idle_timeout
        ),
        host=args.listen_host,
        port=args.listen_port,
        ssl=context,
    )
    LOGGER.info(
        "TLS front listening on %s:%s -> %s:%s",
        args.listen_host,
        args.listen_port,
        args.upstream_host,
        args.upstream_port,
    )
    async with server:
        await server.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--listen-host",
        default="0.0.0.0",  # nosec B104 # serves the private lab Docker network only; compose publishes no host port.
    )
    parser.add_argument("--listen-port", type=int, default=8443)
    parser.add_argument("--upstream-host", default="meshtasticd-ws")
    parser.add_argument("--upstream-port", type=int, default=4404)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=DEFAULT_IDLE_TIMEOUT,
        help="seconds of silence before a splice is closed (bounded)",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
