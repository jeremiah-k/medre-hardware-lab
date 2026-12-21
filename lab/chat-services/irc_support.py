"""Pure helpers for the IRC chat-service qualification.

Standard library only, so the lab's offline tests can import this module
without the campaign's optional dependencies. The campaign entry points
(qualify.sh, qualify.py, wire_boundaries.py) consume these helpers.

The adapter configuration matches the published adapter contract: TLS is
unconditional, one network per adapter instance, and the bridged channels
come from the instance's channel list.
"""

import argparse
import re
from pathlib import Path

ERGO_TLS_CERT = "fullchain.pem"
ERGO_TLS_KEY = "privkey.pem"


def irc_adapter_config(*, server_host, server_port, channels, nickname, sasl_username):
    """The ``irc`` adapter section of the qualification bridge config."""
    for channel in channels:
        if not channel.startswith("#") or any(c in channel for c in " ,:"):
            raise ValueError(f"not a channel shape: {channel!r}")
    return {
        "server": server_host,
        "port": int(server_port),
        "channels": list(channels),
        "nickname": nickname,
        "sasl_mechanism": "PLAIN",
        "sasl_username": sasl_username,
        # The adapter's hard ceiling (config.validate enforces 50..440):
        # relay fidelity is measured at the ceiling, not the default, so
        # the server's prefix arithmetic is what the campaign observes.
        "max_text_bytes": 440,
        # Speed the campaign up; defaults stay operator-facing.
        "connect_timeout_seconds": 10.0,
        "reconnect_delay_seconds": 1.0,
        "reconnect_max_delay_seconds": 5.0,
    }


def route_environment(ssl_cert_file):
    """Environment that makes the route process trust the lab CA.

    pydle builds its TLS context with ssl.SSLContext(PROTOCOL_TLS_CLIENT)
    and set_default_verify_paths(), which honors SSL_CERT_FILE, so the
    campaign's CA is trusted without any adapter-specific option.
    """
    return {"SSL_CERT_FILE": str(ssl_cert_file)}


DEFAULT_OPER_PASSWORD_HASH = (
    "$2a$04$0123456789abcdef0123456789abcdef0123456789abcdef01234"
)


def render_ergo_config(source, target, oper_password_hash=None):
    """Generate an ircd.yaml from the image's own default.yaml.

    The ergo image entrypoint ignores subcommands, so the config is
    rendered from ``/ircd-bin/default.yaml`` instead: drop the plaintext
    :6667 listener, keep the :6697 TLS listener under the default
    certificate file names, point the language pack at its image path,
    and (when a hash is given) replace the default oper block's
    placeholder bcrypt hash so the campaign can KILL the bridge's
    connection for the reconnect leg.
    """
    lines = open(source, encoding="utf-8").read().splitlines(keepends=True)
    out = []
    drop_blank = False
    for line in lines:
        if line.strip() == '":6667":':
            drop_blank = True
            continue
        if drop_blank:
            drop_blank = False
            if line.strip() == "":
                continue
        out.append(line)
    text = "".join(out)
    if '\n        ":6667":' in text:
        raise ValueError("the plaintext listener survived the render")
    text = text.replace("path: languages", "path: /ircd-bin/languages")
    if oper_password_hash:
        if DEFAULT_OPER_PASSWORD_HASH not in text:
            raise ValueError("the default oper password hash was not found")
        text = text.replace(
            f'password: "{DEFAULT_OPER_PASSWORD_HASH}"',
            f'password: "{oper_password_hash}"',
        )
    with open(target, "w", encoding="utf-8") as output:
        output.write(text)


def image_reference(image):
    """A digest-pinned image reference for the campaign to run."""
    if not re.fullmatch(r"[^@:]+@sha256:[0-9a-f]{64}", image):
        raise ValueError(f"not a digest-pinned image reference: {image!r}")
    return image


SCAN_INPUT_FILE = ".irc-scan-secret"


def scan_credential_forms(evidence_dir, username, password, skip_names=()):
    """Count occurrences of the disposable SASL credential in the evidence.

    Scans every regular file (the scan-input file and every name in
    skip_names excepted) and every zip entry, for four forms: the raw
    password, its bare base64, the NUL-prefixed base64, and the base64
    SASL PLAIN payload the client sends (`NUL username NUL password`).
    Returns per-form occurrence and
    file counts, so a campaign report can quote a number instead of a
    claim.
    """
    import base64
    import zipfile

    forms = {
        "raw": password.encode("utf-8"),
        "base64": base64.b64encode(password.encode("utf-8")),
        "base64_nul_prefixed": base64.b64encode(b"\x00" + password.encode("utf-8")),
        "base64_sasl_plain": base64.b64encode(
            f"\x00{username}\x00{password}".encode("utf-8")
        ),
    }
    skip = {SCAN_INPUT_FILE, *skip_names}
    occurrences = {name: 0 for name in forms}
    files = {name: [] for name in forms}
    for path in sorted(Path(evidence_dir).rglob("*")):
        if path.name in skip or not path.is_file():
            continue
        if path.suffix == ".zip":
            with zipfile.ZipFile(path) as archive:
                payloads = [archive.read(entry) for entry in archive.namelist()]
        else:
            try:
                payloads = [path.read_bytes()]
            except OSError:
                continue
        for name, needle in forms.items():
            for payload in payloads:
                count = payload.count(needle)
                if count:
                    occurrences[name] += count
                    if str(path.relative_to(evidence_dir)) not in files[name]:
                        files[name].append(str(path.relative_to(evidence_dir)))
    return {
        name: {"occurrences": occurrences[name], "files": sorted(files[name])}
        for name in forms
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    render = sub.add_parser("render-ergo-config")
    render.add_argument("source")
    render.add_argument("target")
    render.add_argument("--oper-password-hash")
    scan = sub.add_parser("scan-credentials")
    scan.add_argument("evidence_dir", type=Path)
    scan.add_argument("username")
    scan.add_argument("secret")
    scan.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    if args.command == "render-ergo-config":
        render_ergo_config(args.source, args.target, args.oper_password_hash)
    elif args.command == "scan-credentials":
        import json

        result = scan_credential_forms(args.evidence_dir, args.username, args.secret)
        with args.output.open("w", encoding="utf-8") as output:
            json.dump(result, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
