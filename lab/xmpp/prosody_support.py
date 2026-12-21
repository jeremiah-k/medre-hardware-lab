"""Pure helpers for the XMPP lab-route qualification.

Standard library only, so the lab's offline tests can import this module
without the campaign's optional dependencies. The campaign entry points
(qualify.sh, qualify.py, counterpart.py) consume these helpers. The
credential scan reuses the chat-services scanner instead of a local copy
of its file-walking machinery; that import is resolved through the same
sys.path insertion the lab's offline tests use, because the hyphenated
lane directories are not importable packages.
"""

import base64
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

_CHAT_SERVICES = Path(__file__).resolve().parents[1] / "chat-services"
if str(_CHAT_SERVICES) not in sys.path:
    sys.path.insert(0, str(_CHAT_SERVICES))

from irc_support import scan_credential_forms  # noqa: E402

#: The lab server's XMPP domain. The STARTTLS certificate is issued for
#: this name, so every account JID shares it.
LAB_DOMAIN = "localhost"
LAB_MUC_DOMAIN = "conference.localhost"

#: The single host the route's inbound-fetch allowlist admits: the
#: preallocated loopback upload mapping. This is the sanctioned
#: ``allowed_attachment_hosts`` knob, exercised exactly as an operator
#: would configure it; the SSRF guard itself is never touched.
ALLOWED_ATTACHMENT_HOST = "127.0.0.1"

#: The medre attachment budget's default (10 MiB) — the prosody upload
#: ceiling must admit at least one file of that size.
UPLOAD_SIZE_LIMIT = 10 * 1024 * 1024

#: Route policy that admits text and media alike: the generic
#: ``message.created``/``message.text`` set plus ``message.file``.
ROUTE_EVENT_TYPES = ["message.created", "message.text", "message.file"]

#: The 0600 file the campaign shell writes with the disposable account
#: secrets before bring-up. It is the one intentional holder of that
#: material, so the credential scan skips it by name and every other
#: file in the campaign directory must stay clean.
SCAN_INPUT_FILE = ".xmpp-scan-secret"

#: The generated CA private key file is the other intentional holder of
#: scanned-for material; the scan skips it by name so the source key
#: never reads as a leak of itself.
CA_KEY_FILE = "ca.key"


def preallocate_loopback_port() -> int:
    """Pick a loopback port before the container that will serve it exists.

    The prosody ``http_external_url`` must name the host-mapped upload
    port inside the server configuration, which is written before the
    container starts: bind, read, close. The port can in principle be
    stolen between the close and the container's bind; the campaign fails
    loudly in that window instead of papering over it with retries.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _bare_jid_shape(value: object, field: str) -> str:
    """Check the lowercase bare user@domain shape the route config carries.

    The adapter re-validates identities with full RFC 7622 preparation at
    startup; this shape check keeps obviously misrendered campaign
    configuration from reaching a container bring-up.
    """
    if (
        not isinstance(value, str)
        or value.count("@") != 1
        or "/" in value
        or value != value.strip()
        or any(c.isspace() or ord(c) == 127 for c in value)
        or any("A" <= c <= "Z" for c in value)
        or not all(value.split("@"))
    ):
        raise ValueError(f"{field} requires a bare lowercase user@domain JID")
    return value


def xmpp_adapter_config(
    *,
    server_host: str,
    server_port: int,
    jid: str,
    rooms: tuple[str, ...] = (),
    peers: tuple[str, ...] = (),
    nickname: str = "medre",
    allowed_attachment_hosts: tuple[str, ...] = (ALLOWED_ATTACHMENT_HOST,),
    connect_timeout_seconds: float = 10.0,
    reconnect_delay_seconds: float = 1.0,
) -> dict:
    """The ``xmpp`` adapter section of the qualification bridge config.

    Matches the adapter's published schema. The disposable password is
    never part of the section: it travels by environment override, like
    the other chat-service routes.
    """
    _bare_jid_shape(jid, "jid")
    for room in rooms:
        _bare_jid_shape(room, "room")
    for peer in peers:
        _bare_jid_shape(peer, "peer")
    hosts = tuple(allowed_attachment_hosts)
    for host in hosts:
        if (
            not isinstance(host, str)
            or not host
            or host != host.lower()
            or host != host.strip()
            or any(c.isspace() or ord(c) == 127 for c in host)
        ):
            raise ValueError(
                "allowed_attachment_hosts entries must be lowercase hosts "
                "without whitespace or controls"
            )
    return {
        "jid": jid,
        "rooms": list(rooms),
        "peers": list(peers),
        "nickname": nickname,
        "host": server_host,
        "port": int(server_port),
        "allowed_attachment_hosts": list(hosts),
        # Speed the campaign up; defaults stay operator-facing.
        "connect_timeout_seconds": connect_timeout_seconds,
        "reconnect_delay_seconds": reconnect_delay_seconds,
    }


def build_bridge_config(
    *,
    homeserver: str,
    bridge_user_id: str,
    muc_room_id: str,
    direct_room_id: str,
    xmpp_adapter: dict,
    muc_room_jid: str,
    direct_peer_jid: str,
) -> dict:
    """The matrix-xmpp qualification bridge config.

    Two bidirectional routes keep the case assertions independent: one
    matrix room pairs with the MUC room, the other with the direct peer.
    The generic attachment policy is enabled here — it defaults to
    disabled and every attachment case would otherwise degrade to
    ``policy_disabled`` descriptors.
    """
    return {
        "runtime": {"name": "matrix-xmpp"},
        "storage": {"backend": "sqlite"},
        "attachments": {"enabled": True},
        "adapters": {
            "matrix": {
                "matrix_bridge": {
                    "homeserver": homeserver,
                    "user_id": bridge_user_id,
                    "room_allowlist": [muc_room_id, direct_room_id],
                    "encryption_mode": "plaintext",
                },
            },
            "xmpp": {"xmpp_bridge": dict(xmpp_adapter)},
        },
        "routes": {
            "matrix_xmpp_muc": {
                "source_adapters": ["matrix_bridge"],
                "dest_adapters": ["xmpp_bridge"],
                "source_room": muc_room_id,
                "dest_channel": muc_room_jid,
                "directionality": "bidirectional",
                "policy": {"allowed_event_types": list(ROUTE_EVENT_TYPES)},
            },
            "matrix_xmpp_direct": {
                "source_adapters": ["matrix_bridge"],
                "dest_adapters": ["xmpp_bridge"],
                "source_room": direct_room_id,
                "dest_channel": direct_peer_jid,
                "directionality": "bidirectional",
                "policy": {"allowed_event_types": list(ROUTE_EVENT_TYPES)},
            },
        },
    }


def render_prosody_config(
    *, external_url: str, upload_size_limit: int = UPLOAD_SIZE_LIMIT
) -> str:
    """Render the disposable prosody configuration.

    Loopback-only by construction: registration closed (accounts are
    provisioned through prosodyctl before the server starts), s2s closed,
    plaintext c2s refused, MUC rooms unlock instantly (the adapter
    creates the room by joining; nobody submits a config form), and the
    HTTP upload service pinned to the
    preallocated host mapping through ``http_external_url`` — prosody's
    slot URLs carry that base, so the route's allowlisted host is the
    only host any slot can name.
    """
    parts = urlsplit(external_url)
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or parts.port is None
        or parts.username is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "external_url must be a loopback http URL with an explicit port"
        )
    if upload_size_limit <= 0:
        raise ValueError("upload_size_limit must be positive")
    return f"""-- Generated for the lab XMPP route qualification; never committed.
-- Disposable loopback server: registration closed, s2s closed, one MUC.

admins = {{}}
allow_registration = false
authentication = "internal_hashed"

modules_enabled = {{
    "roster";
    "saslauth";
    "tls";
    "disco";
    "ping";
    "http";
    "http_file_share";
}}

c2s_ports = {{ 5222 }}
s2s_ports = {{}}
http_ports = {{ 5280 }}
-- The container-side default binds HTTP to the container's own
-- loopback, which a docker publish cannot reach; the host-side
-- exposure stays loopback-only through the publish mapping.
http_interface = {{ "*" }}
-- Slot URLs carry the preallocated loopback host, so every upload
-- request arrives with a Host header no virtual host owns; this is
-- what routes those requests to the host that serves the uploads.
http_default_host = "{LAB_DOMAIN}"
http_external_url = "{external_url}"

c2s_require_encryption = true

http_file_share_size_limit = {upload_size_limit}
http_file_share_daily_quota = {upload_size_limit * 10}
http_file_share_expires_after = "1d"

certificates = "certs"

VirtualHost "{LAB_DOMAIN}"

Component "{LAB_MUC_DOMAIN}" "muc"
    muc_room_locking = false

log = {{ info = "*console" }}
"""


def slot_url_hosts(get_url: str, put_url: str) -> tuple[tuple[str, int], ...]:
    """Parse a slot response's URLs and hold them to the preallocated shape.

    Both the PUT and the GET must name the allowlisted loopback host with
    an explicit port before the campaign uploads anything: a slot that
    drifted to another host would exercise a different admission path
    than the configured knob.
    """
    hosts = []
    for url in (get_url, put_url):
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname is None or parts.port is None:
            raise ValueError(f"upload host malformed in slot URL: {url!r}")
        if parts.hostname != ALLOWED_ATTACHMENT_HOST:
            raise ValueError(
                f"upload host {parts.hostname!r} is not the preallocated "
                f"loopback mapping: {url!r}"
            )
        hosts.append((parts.hostname, parts.port))
    return tuple(hosts)


def rewrite_upload_host(url: str, host: str) -> str:
    """Swap a slot URL's hostname, keeping port, path, query and fragment.

    This is how the negative case turns a legitimately issued slot URL
    into its not-allowlisted lookalike: the server issued
    ``http://127.0.0.1:<port>/...``, the stanza carries
    ``http://localhost:<port>/...`` — a bare hostname that resolves to
    loopback but is not on the allowlist.
    """
    parts = urlsplit(url)
    port = "" if parts.port is None else f":{parts.port}"
    return urlunsplit(
        (parts.scheme, f"{host}{port}", parts.path, parts.query, parts.fragment)
    )


def scan_generated_material(evidence_dir: Path, credentials: dict) -> dict:
    """Count generated credential material across everything written.

    Every regular file and zip entry in the campaign directory is scanned
    for each named credential's raw and bare-base64 forms. The chat-services
    scanner owns the file walk (and computes the SASL payload forms the
    IRC route needs); XMPP authenticates by SCRAM, so only the raw and
    base64 forms are meaningful here, and the same function covers the
    generated CA key body as a credential of its own, in both its
    newline-free and its PEM-wrapped representation. Beside the shared
    scanner's forms, the SASL PLAIN transcription is scanned twice: the
    shared ``base64_sasl_plain`` form and an XMPP-shaped form whose RFC
    4616 message carries the account's bare JID as its authorization
    identifier — ``NUL authzid NUL authcid NUL password`` — a full
    transcribed exchange the IRC-shaped form cannot match. The
    scan-input file and the generated key file are excluded from the
    walk: they are the intentional holders of the scanned-for material,
    so the counts describe the rest of the evidence.
    """
    result = {}
    for name, (username, secret) in sorted(credentials.items()):
        forms = scan_credential_forms(
            evidence_dir, username, secret, skip_names=(SCAN_INPUT_FILE, CA_KEY_FILE)
        )
        needle = base64.b64encode(
            f"\x00{username}@{LAB_DOMAIN}\x00{username}\x00{secret}".encode()
        )
        result[name] = {
            "raw": forms["raw"],
            "base64": forms["base64"],
            "base64_sasl_plain": forms["base64_sasl_plain"],
            "base64_sasl_plain_xmpp_authzid": _count_needle(evidence_dir, needle),
        }
    return result


def _count_needle(evidence_dir: Path, needle: bytes) -> dict:
    """Count one needle over the same files the shared scanner walks."""
    import zipfile

    occurrences = 0
    files = []
    for path in sorted(Path(evidence_dir).rglob("*")):
        if path.name in (SCAN_INPUT_FILE, CA_KEY_FILE) or not path.is_file():
            continue
        if path.suffix == ".zip":
            with zipfile.ZipFile(path) as archive:
                payloads = [archive.read(entry) for entry in archive.namelist()]
        else:
            try:
                payloads = [path.read_bytes()]
            except OSError:
                continue
        for payload in payloads:
            count = payload.count(needle)
            if count:
                occurrences += count
                relative = str(path.relative_to(evidence_dir))
                if relative not in files:
                    files.append(relative)
    return {"occurrences": occurrences, "files": sorted(files)}


def main(argv=None):
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    render = sub.add_parser("render-prosody-config")
    render.add_argument("--external-url", required=True)
    render.add_argument("--upload-size-limit", type=int, default=UPLOAD_SIZE_LIMIT)
    render.add_argument("target", type=Path)
    scan = sub.add_parser("scan-credentials")
    scan.add_argument("evidence_dir", type=Path)
    scan.add_argument("output", type=Path)
    scan.add_argument("credentials", nargs="+", metavar="NAME")
    args = parser.parse_args(argv)
    if args.command == "render-prosody-config":
        args.target.write_text(
            render_prosody_config(
                external_url=args.external_url,
                upload_size_limit=args.upload_size_limit,
            ),
            encoding="utf-8",
        )
    elif args.command == "scan-credentials":
        if len(args.credentials) % 3:
            parser.error("credentials come in NAME USER SECRET triples")
        triples = iter(args.credentials)
        credentials = {
            name: (user, secret)
            for name, user, secret in zip(triples, triples, triples, strict=False)
        }
        result = scan_generated_material(args.evidence_dir, credentials)
        with args.output.open("w", encoding="utf-8") as output:
            json.dump(result, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
