"""WebSocket PhoneAPI qualification client for the `websocket` profile.

Runs INSIDE the ws-probe container (mtjk is installed there; the ws node,
its peer and the TLS front are reachable over the compose network).

Subcommands (all print one JSON verdict on stdout):

    check-transport                 exit 0 when the mtjk WebSocket transport
                                    and the websockets library are
                                    importable; exit 2 otherwise (the
                                    scenario layer turns that into a SKIP
                                    naming the lab-tools image rebuild the
                                    transport pin requires).

    probe HOST PORT [--tls --ca F --server-name N]
        Raw WebSocket upgrade against /api/v1/ws. Reports the HTTP
        status: 101 means the PhoneAPI WebSocket route is live, 404 means
        the firmware build predates it. Stdlib only, so it runs against
        any installed mtjk.

    roundtrip HOST PORT --peer-host P --peer-port Q --marker M
        [--tls --ca F --server-name N] [--phase-timeout S]
        One full delivery cycle through the WebSocket transport: connect,
        send M over WebSocket, sniff M arriving on the PEER node (sim
        radio), inject M-in from the peer, receive M-in on the SAME
        WebSocket session, close cleanly.

    evict HOST PORT --peer-host P --peer-port Q
        --ca F --server-name N [--stage-timeout S]
        Stage the single-slot eviction: hold the slot with the mtjk
        client, take it with a second transient WebSocket client, capture
        the close the primary observed (4001, "replaced"), yield the
        slot, reopen with the explicit connect() the transport requires,
        and prove recovery with a peer-sniffed send.

    soak HOST PORT --peer-host P --peer-port Q [--rounds N --interval S
        --evict-every K --deadline S] [--tls --ca F --server-name N]
        Bounded soak: keepalive endurance (the session idles between
        rounds) plus periodic staged 4001 evictions with explicit
        reconnects, one peer-sniffed round trip per round.

Interface hygiene: packets are tagged with the interface they arrived
on, so a peer sniff can never match a packet delivered on the WebSocket
session (and vice versa), whatever the node's own-transmission echo
behavior is. The single-slot rule is respected everywhere: only this
client (plus the deliberate transient in evict/soak) ever attaches to
the ws node, and the peer node never carries more than the one sniff/
inject client.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import socket
import ssl
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import radio  # scenarios/lib/radio.py: peer TCP connect/inject/packet views

PEER_PATH = "/api/v1/ws"
REPLACED_FAILURE_SIGNATURE = "replaced by another client"
TRANSPORT_HINT = (
    "the mtjk pin in lab/tools/Dockerfile is 2.7.11.post15, which ships "
    "the WebSocket transport with websockets as a base dependency; "
    "rebuild the lab-tools image (lab/up.sh --websocket or compose build "
    "lab-tools) so the running image installs it"
)


def out(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def tls_context_or_none(args: argparse.Namespace) -> ssl.SSLContext | None:
    """The caller-supplied context for wss:// endpoints (None for ws://)."""
    if not args.tls:
        return None
    return ssl.create_default_context(cafile=args.ca)


def transport_import_error() -> str | None:
    """Why the WebSocket transport is unavailable, or None when it is not."""
    try:
        import websockets  # noqa: F401
    except ImportError as exc:
        return f"websockets import failed: {exc}"
    try:
        from meshtastic.websocket_interface import (  # noqa: F401
            WebSocketInterface,
        )
    except ImportError as exc:
        return f"meshtastic.websocket_interface import failed: {exc}"
    return None


def _validate_ws_interface_server_name(args: argparse.Namespace) -> None:
    """Reject --server-name values that WebSocketInterface cannot honor."""
    if not args.server_name:
        return
    if not args.tls:
        raise ValueError("--server-name requires --tls for WebSocketInterface commands")
    if args.server_name != args.host:
        raise ValueError(
            f"--server-name {args.server_name!r} cannot differ from host "
            f"{args.host!r}: WebSocketInterface verifies against the endpoint URL host"
        )


def open_ws_interface(args: argparse.Namespace, connect_timeout: float = 30.0):
    """A connected WebSocketInterface, or an exception explaining why not."""
    _validate_ws_interface_server_name(args)
    from meshtastic.websocket_interface import WebSocketInterface

    scheme = "wss" if args.tls else "ws"
    return WebSocketInterface(
        f"{scheme}://{args.host}:{args.port}",
        connectTimeout=connect_timeout,
        tlsContext=tls_context_or_none(args),
    )


class PacketCollector:
    """Collect text packets from meshtastic.receive, tagged by interface."""

    def __init__(self) -> None:
        from pubsub import pub

        self.arrivals: list[tuple[int, dict]] = []
        self._consumed = 0
        pub.subscribe(self._on_packet, "meshtastic.receive")

    def _on_packet(self, packet, interface) -> None:  # noqa: ANN001 - pubsub signature
        if isinstance(packet, dict):
            view = radio._packet_view(packet)
            if view is not None:
                self.arrivals.append((id(interface), view))

    def wait_for(
        self,
        interface,
        predicate,
        timeout: float,
    ) -> tuple[dict | None, int]:
        """The first packet on `interface` satisfying predicate, or None.

        The second return is the number of text packets seen in total, so
        a timeout verdict can distinguish silence from cross-traffic.
        """
        deadline = time.monotonic() + timeout
        interface_id = id(interface)
        while True:
            fresh = self.arrivals[self._consumed :]
            self._consumed += len(fresh)
            seen = len(self.arrivals)
            for arrival_interface, view in fresh:
                if arrival_interface == interface_id and predicate(view):
                    return view, seen
            if time.monotonic() >= deadline:
                return None, seen
            time.sleep(0.2)

    def close(self) -> None:
        from pubsub import pub

        pub.unsubscribe(self._on_packet, "meshtastic.receive")


def wait_ws_text(collector: PacketCollector, interface, text: str, timeout: float):
    """Wait for a text packet carrying `text` on the WebSocket session."""
    return collector.wait_for(
        interface, lambda view: text in (view["text"] or ""), timeout
    )


def wait_peer_text(collector: PacketCollector, peer, text: str, timeout: float):
    """Sniff the PEER node's fromRadio stream for `text` (bounded)."""
    return collector.wait_for(peer, lambda view: text in (view["text"] or ""), timeout)


def close_quietly(interface) -> None:
    with contextlib.suppress(Exception):
        interface.close()


# --- check-transport -----------------------------------------------------------


def cmd_check_transport(_args: argparse.Namespace) -> int:
    error = transport_import_error()
    if error is None:
        out({"transport": "available"})
        return 0
    out({"transport": "unavailable", "error": error, "hint": TRANSPORT_HINT})
    return 2


# --- probe (stdlib only) -------------------------------------------------------


def raw_upgrade(
    host: str,
    port: int,
    context: ssl.SSLContext | None,
    server_name: str | None,
) -> int:
    """Send a WebSocket upgrade to /api/v1/ws and return the HTTP status."""
    key = base64.b64encode(b"medre-lab-ws-probe").decode()
    request = (
        f"GET {PEER_PATH} HTTP/1.1\r\n"
        f"Host: {server_name or host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    raw = socket.create_connection((host, port), timeout=8)
    try:
        if context is not None:
            raw = context.wrap_socket(raw, server_hostname=server_name or host)
        raw.sendall(request.encode())
        response = b""
        while b"\r\n" not in response:
            chunk = raw.recv(4096)
            if not chunk:
                break
            response += chunk
        status_line = response.split(b"\r\n", 1)[0].decode("latin-1")
        parts = status_line.split(" ")
        return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    finally:
        raw.close()


def cmd_probe(args: argparse.Namespace) -> int:
    try:
        status = raw_upgrade(
            args.host, args.port, tls_context_or_none(args), args.server_name
        )
    except (OSError, ssl.SSLError) as exc:
        out({"error": f"cannot reach {args.host}:{args.port}: {exc}"})
        return 1
    if status == 101:
        route, detail = "present", "WebSocket upgrade accepted"
    elif status == 0:
        route = "silent"
        detail = (
            "the connection closed without an HTTP response: the plain "
            "PhoneAPI listener behind this endpoint is absent"
        )
    elif status in (400, 404, 405):
        route = "absent"
        detail = "the PhoneAPI WebSocket route is absent from this build"
    else:
        route, detail = "unknown", f"unexpected status {status}"
    out(
        {
            "host": args.host,
            "port": args.port,
            "tls": args.tls,
            "status": status,
            "route": route,
            "detail": detail,
        }
    )
    return 0 if route == "present" else 1


# --- roundtrip -----------------------------------------------------------------


def cmd_roundtrip(args: argparse.Namespace) -> int:
    error = transport_import_error()
    if error is not None:
        out({"error": error, "hint": TRANSPORT_HINT})
        return 2

    scheme = "wss" if args.tls else "ws"
    marker_in = args.marker + "-in"
    verdict: dict = {
        "endpoint": f"{scheme}://{args.host}:{args.port}",
        "tls": args.tls,
        "marker_out": args.marker,
        "marker_in": marker_in,
    }
    try:
        _validate_ws_interface_server_name(args)
    except ValueError as exc:
        verdict["error"] = f"{type(exc).__name__}: {exc}"
        out(verdict)
        return 1
    peer = None
    collector = PacketCollector()
    ws_interface = None
    try:
        peer = radio.connect(args.peer_host, args.peer_port)
        ws_interface = open_ws_interface(args)
        verdict["connected"] = True

        sent = ws_interface.sendText(args.marker)
        verdict["ws_send_packet_id"] = getattr(sent, "id", None)
        sniffed, seen = wait_peer_text(collector, peer, args.marker, args.phase_timeout)
        verdict["peer_sniff"] = sniffed
        verdict["peer_packets_seen"] = seen
        if sniffed is None:
            verdict["error"] = "marker_out never reached the peer node"
            out(verdict)
            return 1

        peer_sent = radio.send_text(peer, marker_in, None, None)
        verdict["peer_send_packet_id"] = peer_sent.get("packet_id")
        received, seen = wait_ws_text(
            collector, ws_interface, marker_in, args.phase_timeout
        )
        verdict["ws_receive_packets_seen"] = seen
        verdict["ws_receive"] = received
        if received is None:
            verdict["error"] = "peer injection never arrived on the WebSocket session"
            out(verdict)
            return 1
        out(verdict)
        return 0
    except Exception as exc:  # noqa: BLE001 - reported as JSON
        verdict["error"] = f"{type(exc).__name__}: {exc}"
        out(verdict)
        return 1
    finally:
        collector.close()
        if ws_interface is not None:
            close_quietly(ws_interface)
        if peer is not None:
            close_quietly(peer)


# --- evict ---------------------------------------------------------------------


async def _open_evictor(args: argparse.Namespace, stage_timeout: float):
    """A raw transient WebSocket client that takes the radio's slot."""
    import websockets

    if args.server_name and not args.tls:
        raise ValueError("--server-name requires --tls for evictor connections")
    connect_kwargs: dict = {
        "ssl": tls_context_or_none(args),
        "open_timeout": stage_timeout,
        "close_timeout": 5,
        "compression": None,
    }
    if args.tls and args.server_name:
        connect_kwargs["server_hostname"] = args.server_name
    return await websockets.connect(
        f"{'wss' if args.tls else 'ws'}://{args.host}:{args.port}{PEER_PATH}",
        **connect_kwargs,
    )


async def _close_evictor(evictor, code: int = 1000) -> None:
    await evictor.close(code=code)


async def _eviction_cycle(
    args: argparse.Namespace,
    stage_timeout: float,
    wait_replaced,  # Callable[[float], str | None]; sync poll, runs on the loop
) -> str | None:
    """Open the transient, let the caller observe the displaced primary,
    yield the slot. Open and close share ONE event loop: a websockets
    connection's futures belong to the loop that opened it, so closing
    from a second loop fails."""
    evictor = await _open_evictor(args, stage_timeout)
    try:
        return wait_replaced(stage_timeout)
    finally:
        with contextlib.suppress(Exception):
            await _close_evictor(evictor)


def _wait_replaced(ws_interface, stage_timeout: float) -> str | None:
    """The primary's close detail once the eviction lands, or None."""
    deadline = time.monotonic() + stage_timeout
    while time.monotonic() < deadline:
        failure = ws_interface.failure
        if failure is not None and not ws_interface.isConnected.is_set():
            return f"{type(failure).__name__}: {failure}"
        time.sleep(0.2)
    return None


def _reconnect(interface, attempts: int = 6, pause: float = 1.0) -> None:
    """Call connect() until the retired reader thread allows it."""
    from meshtastic.stream_interface import StreamInterface

    for attempt in range(attempts):
        try:
            interface.connect()
            return
        except StreamInterface.StreamInterfaceError as exc:
            if "still alive" not in str(exc) or attempt == attempts - 1:
                raise
        time.sleep(pause)


def cmd_evict(args: argparse.Namespace) -> int:
    error = transport_import_error()
    if error is not None:
        out({"error": error, "hint": TRANSPORT_HINT})
        return 2

    scheme = "wss" if args.tls else "ws"
    verdict: dict = {"endpoint": f"{scheme}://{args.host}:{args.port}"}
    ws_interface = None
    peer = None
    try:
        ws_interface = open_ws_interface(args)
        if not ws_interface.isConnected.wait(args.stage_timeout):
            verdict["error"] = "primary client never completed its config handshake"
            out(verdict)
            return 1
        verdict["primary_connected"] = True

        failure = asyncio.run(
            _eviction_cycle(
                args,
                args.stage_timeout,
                lambda budget: _wait_replaced(ws_interface, budget),
            )
        )
        verdict["evictor_connected"] = True
        verdict["primary_failure"] = failure
        verdict["observed_close_code"] = (
            4001
            if failure is not None and REPLACED_FAILURE_SIGNATURE in failure
            else None
        )
        if verdict["observed_close_code"] != 4001:
            verdict["error"] = (
                "the primary client did not observe the 4001 replaced close"
            )
            out(verdict)
            return 1
        verdict["evictor_yielded"] = True

        _reconnect(ws_interface)
        if not ws_interface.isConnected.wait(args.stage_timeout):
            verdict["error"] = "explicit connect() did not reopen the session"
            out(verdict)
            return 1
        verdict["reconnected"] = True

        marker = f"EVICTION-RECOVERY-{int(time.time())}"
        collector = PacketCollector()
        try:
            peer = radio.connect(args.peer_host, args.peer_port)
            sent = ws_interface.sendText(marker)
            verdict["recovery_packet_id"] = getattr(sent, "id", None)
            sniffed, seen = wait_peer_text(collector, peer, marker, args.stage_timeout)
        finally:
            collector.close()
        verdict["recovery_peer_sniff"] = sniffed
        verdict["recovery_packets_seen"] = seen
        if sniffed is None:
            verdict["error"] = "recovery send never reached the peer node"
            out(verdict)
            return 1
        out(verdict)
        return 0
    except Exception as exc:  # noqa: BLE001 - reported as JSON
        verdict["error"] = f"{type(exc).__name__}: {exc}"
        out(verdict)
        return 1
    finally:
        if ws_interface is not None:
            close_quietly(ws_interface)
        if peer is not None:
            close_quietly(peer)


# --- soak ----------------------------------------------------------------------


async def _stage_eviction(args: argparse.Namespace, stage_timeout: float) -> None:
    """Take the slot with the transient, hold it briefly, yield it."""
    evictor = await _open_evictor(args, stage_timeout)
    await asyncio.sleep(0.5)
    await _close_evictor(evictor)


def _soak_budget(deadline: float, cap: float) -> float:
    """Remaining seconds before `deadline`, bounded above by `cap`."""
    return max(0.0, min(cap, deadline - time.monotonic()))


def cmd_soak(args: argparse.Namespace) -> int:
    error = transport_import_error()
    if error is not None:
        out({"error": error, "hint": TRANSPORT_HINT})
        return 2

    scheme = "wss" if args.tls else "ws"
    verdict: dict = {
        "endpoint": f"{scheme}://{args.host}:{args.port}",
        "rounds_requested": args.rounds,
        "evict_every": args.evict_every,
        "interval": args.interval,
        "rounds_ok": 0,
        "evictions": 0,
        "reconnects": 0,
        "max_roundtrip_latency": 0.0,
        "failures": [],
    }
    try:
        _validate_ws_interface_server_name(args)
    except ValueError as exc:
        verdict["error"] = f"{type(exc).__name__}: {exc}"
        out(verdict)
        return 1
    deadline = time.monotonic() + args.deadline
    ws_interface = None
    collector = PacketCollector()
    peer = None
    try:
        peer = radio.connect(args.peer_host, args.peer_port)
        for round_index in range(1, args.rounds + 1):
            connect_budget = _soak_budget(deadline, args.stage_timeout)
            if connect_budget <= 0:
                verdict["failures"].append(f"round {round_index}: soak deadline hit")
                break
            if ws_interface is None:
                ws_interface = open_ws_interface(args)
            elif not ws_interface.isConnected.is_set():
                _reconnect(ws_interface)
                verdict["reconnects"] += 1
            connect_budget = _soak_budget(deadline, args.stage_timeout)
            if connect_budget <= 0:
                verdict["failures"].append(f"round {round_index}: soak deadline hit")
                break
            if not ws_interface.isConnected.wait(connect_budget):
                verdict["failures"].append(f"round {round_index}: not connected")
                break

            started = time.monotonic()
            marker = f"SOAK-{round_index}-{int(started)}"
            marker_in = marker + "-in"
            outbound_budget = _soak_budget(deadline, args.phase_timeout)
            if outbound_budget <= 0:
                verdict["failures"].append(f"round {round_index}: soak deadline hit")
                break
            ws_interface.sendText(marker)
            sniffed, _ = wait_peer_text(collector, peer, marker, outbound_budget)
            if sniffed is None:
                verdict["failures"].append(
                    f"round {round_index}: outbound marker never sniffed"
                )
                break
            inbound_budget = _soak_budget(deadline, args.phase_timeout)
            if inbound_budget <= 0:
                verdict["failures"].append(f"round {round_index}: soak deadline hit")
                break
            radio.send_text(peer, marker_in, None, None)
            received, _ = wait_ws_text(
                collector, ws_interface, marker_in, inbound_budget
            )
            if received is None:
                verdict["failures"].append(
                    f"round {round_index}: inbound marker never received"
                )
                break
            finished = time.monotonic()
            if finished >= deadline:
                verdict["failures"].append(f"round {round_index}: soak deadline hit")
                break
            latency = finished - started
            verdict["rounds_ok"] += 1
            verdict["max_roundtrip_latency"] = round(
                max(verdict["max_roundtrip_latency"], latency), 3
            )

            if args.evict_every and round_index % args.evict_every == 0:
                evict_budget = _soak_budget(deadline, args.stage_timeout)
                if evict_budget <= 0:
                    verdict["failures"].append(
                        f"round {round_index}: soak deadline hit"
                    )
                    break
                verdict["evictions"] += 1
                asyncio.run(_stage_eviction(args, evict_budget))
                replaced_budget = _soak_budget(deadline, args.stage_timeout)
                if replaced_budget <= 0:
                    verdict["failures"].append(
                        f"round {round_index}: soak deadline hit"
                    )
                    break
                failure = _wait_replaced(ws_interface, replaced_budget)
                if failure is None or REPLACED_FAILURE_SIGNATURE not in failure:
                    verdict["failures"].append(
                        f"round {round_index}: staged eviction did not "
                        "produce the 4001 replaced close"
                    )
                    break
                reconnect_budget = _soak_budget(deadline, args.stage_timeout)
                if reconnect_budget <= 0:
                    verdict["failures"].append(
                        f"round {round_index}: soak deadline hit"
                    )
                    break
                _reconnect(ws_interface)
                verdict["reconnects"] += 1
                if not ws_interface.isConnected.wait(
                    _soak_budget(deadline, args.stage_timeout)
                ):
                    verdict["failures"].append(
                        f"round {round_index}: reconnect after 4001 failed"
                    )
                    break

            if round_index < args.rounds:
                sleep_budget = _soak_budget(deadline, args.interval)
                if sleep_budget <= 0:
                    verdict["failures"].append(
                        f"round {round_index + 1}: soak deadline hit"
                    )
                    break
                time.sleep(sleep_budget)
        if not verdict["failures"] and time.monotonic() >= deadline:
            verdict["failures"].append("soak deadline hit")
        verdict["verdict"] = "pass" if not verdict["failures"] else "fail"
        out(verdict)
        return 0 if not verdict["failures"] else 1
    except Exception as exc:  # noqa: BLE001 - reported as JSON
        verdict["error"] = f"{type(exc).__name__}: {exc}"
        out(verdict)
        return 1
    finally:
        collector.close()
        if ws_interface is not None:
            close_quietly(ws_interface)
        if peer is not None:
            close_quietly(peer)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_endpoint(p):
        p.add_argument("host")
        p.add_argument("port", type=int)
        p.add_argument("--tls", action="store_true")
        p.add_argument("--ca", default=None)
        p.add_argument("--server-name", default=None)
        return p

    sub.add_parser("check-transport")
    add_endpoint(sub.add_parser("probe"))

    p = add_endpoint(sub.add_parser("roundtrip"))
    p.add_argument("--peer-host", required=True)
    p.add_argument("--peer-port", type=int, required=True)
    p.add_argument("--marker", required=True)
    p.add_argument("--phase-timeout", type=float, default=45.0)

    p = add_endpoint(sub.add_parser("evict"))
    p.add_argument("--peer-host", required=True)
    p.add_argument("--peer-port", type=int, required=True)
    p.add_argument("--stage-timeout", type=float, default=30.0)

    p = add_endpoint(sub.add_parser("soak"))
    p.add_argument("--peer-host", required=True)
    p.add_argument("--peer-port", type=int, required=True)
    p.add_argument("--rounds", type=int, default=6)
    p.add_argument("--interval", type=float, default=10.0)
    p.add_argument("--evict-every", type=int, default=3)
    p.add_argument("--deadline", type=float, default=300.0)
    p.add_argument("--phase-timeout", type=float, default=45.0)
    p.add_argument("--stage-timeout", type=float, default=30.0)

    args = parser.parse_args()
    commands = {
        "check-transport": cmd_check_transport,
        "probe": cmd_probe,
        "roundtrip": cmd_roundtrip,
        "evict": cmd_evict,
        "soak": cmd_soak,
    }
    return commands[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
