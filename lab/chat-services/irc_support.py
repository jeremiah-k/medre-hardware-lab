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


def render_ergo_config(source, target):
    """Generate an ircd.yaml from the image's own default.yaml.

    The ergo image entrypoint ignores subcommands, so the config is
    rendered from ``/ircd-bin/default.yaml`` instead: drop the plaintext
    :6667 listener, keep the :6697 TLS listener under the default
    certificate file names, and point the language pack at its image path.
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
    with open(target, "w", encoding="utf-8") as output:
        output.write(text)


def image_reference(image):
    """A digest-pinned image reference for the campaign to run."""
    if not re.fullmatch(r"[^@:]+@sha256:[0-9a-f]{64}", image):
        raise ValueError(f"not a digest-pinned image reference: {image!r}")
    return image


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    render = sub.add_parser("render-ergo-config")
    render.add_argument("source")
    render.add_argument("target")
    args = parser.parse_args(argv)
    if args.command == "render-ergo-config":
        render_ergo_config(args.source, args.target)


if __name__ == "__main__":
    main()
