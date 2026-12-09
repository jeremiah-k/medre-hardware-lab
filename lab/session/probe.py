#!/usr/bin/env python3
"""Offline health/poll probe for the hardware lab's SOGS lane.

Runs one-shot in a container on the lane's private network
(docs/sogs-qualification.md). It proves the lane serves the client-facing
SOGS API that Session clients speak:

1. the running sogs package is the pinned source baked at /opt/sogs, not
   the dependency-closure copy from the deb package;
2. the unauthenticated /capabilities endpoint answers;
3. the seeded room answers the public web viewer, whose join URL carries
   the server public key;
4. a blinded synthetic identity reads the room and its metadata (pollInfo);
5. one posted message round-trips the message cursor, and the cursor
   settles behind it.

Offline and loopback contract: the probe's only HTTP peer is the local
SOGS server named on the command line (an in-network hostname or a
loopback address); any other host, and any non-plain-HTTP URL, is refused
before a request is made, and a redirect is refused rather than followed,
so the contract holds for every exchange. The synthetic identity is
generated in this process from the OS random source, lives only for the
run, and is never printed: the lab volume's own blinded user rows are the
only record of it.
"""

import base64
import collections
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ROOM_TOKEN = "interop"

# The offline/loopback contract: the only HTTP peers the probe may talk to
# are the in-network server hostname and host loopback names. check_base_url
# refuses anything else before a request is made.
ALLOWED_HOSTS = {"sogs", "127.0.0.1", "localhost"}


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Redirect refusal keeps the offline contract true for every exchange,
    not only the first request: a redirect would move the probe's peer
    choice outside the validated lab peer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(
            f"refusing redirect away from the lab peer: {newurl}"
        )


# One shared opener: every exchange of the run refuses redirects.
_OPENER = urllib.request.build_opener(_RefuseRedirects)

Check = collections.namedtuple("Check", ["name", "run"])


def check_base_url(base_url):
    """Validates the target against the offline/loopback contract and
    returns the base URL without a trailing slash."""
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "http":
        raise ValueError(f"refusing non-plain-HTTP target: {base_url}")
    if parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError(f"refusing target outside the lab: {base_url}")
    return base_url.rstrip("/")


def build_identity():
    """Generates the run's ephemeral synthetic identity from the OS random
    source. It is created here, used here, and recorded nowhere except the
    lab volume's own blinded user rows; it is never printed."""
    import nacl.signing

    return nacl.signing.SigningKey(os.urandom(32))


def fetch_server_pubkey(base, token):
    """Reads the server public key from the PUBLIC room viewer page: the
    join URL every visitor sees carries it, so no server material is
    touched."""
    status, body = _http(base, f"/r/{token}/")
    assert status == 200, f"room viewer returned {status}"
    match = re.search(r"public_key=([0-9a-f]{64})", body.decode("utf-8", "replace"))
    assert match, "room viewer page carries no join URL"
    return bytes.fromhex(match.group(1))


def _blinded_material(sk, server_pk):
    """Derives the blinded Ed25519 key for the server's blinding factor:
    k = reduce(blake2b64(server_pk)), ka = k*a, kA = k*A (the blinded id is
    15 || kA)."""
    import nacl.bindings as sodium

    a = sk.to_curve25519_private_key().encode()
    k = sodium.crypto_core_ed25519_scalar_reduce(
        hashlib.blake2b(server_pk, digest_size=64).digest()
    )
    ka = sodium.crypto_core_ed25519_scalar_mul(k, a)
    kA = sodium.crypto_scalarmult_ed25519_base_noclamp(ka)
    return a, k, ka, kA


def _blinded_signature(sk, server_pk, ka, kA, message):
    """Computes the blinded Ed25519 signature the SOGS API expects: a
    standard Ed25519 signing whose r mixes in kA for domain separation."""
    import nacl.bindings as sodium

    H_rh = hashlib.sha512(sk.encode()).digest()[32:]
    r = sodium.crypto_core_ed25519_scalar_reduce(
        hashlib.sha512(H_rh + kA + message).digest()
    )
    sig_R = sodium.crypto_scalarmult_ed25519_base_noclamp(r)
    HRAM = sodium.crypto_core_ed25519_scalar_reduce(
        hashlib.sha512(sig_R + kA + message).digest()
    )
    sig_s = sodium.crypto_core_ed25519_scalar_add(
        r, sodium.crypto_core_ed25519_scalar_mul(HRAM, ka)
    )
    return sig_R + sig_s


def blinded_headers(sk, server_pk, method, path, body=b""):
    """Builds the X-SOGS-* request headers for a blinded request per the
    authentication spec: the signature covers the server public key, a
    fresh 16-byte nonce, the unix timestamp, the method, the decoded path,
    and the blake2b64 body hash when a body is present."""
    a, k, ka, kA = _blinded_material(sk, server_pk)
    nonce = os.urandom(16)
    ts = str(int(time.time())).encode()
    to_sign = [server_pk, nonce, ts, method.encode(), path.encode()]
    if body:
        to_sign.append(hashlib.blake2b(body, digest_size=64).digest())
    message = b"".join(to_sign)
    return (
        {
            "X-SOGS-Pubkey": "15" + kA.hex(),
            "X-SOGS-Nonce": base64.b64encode(nonce).decode(),
            "X-SOGS-Timestamp": ts.decode(),
            "X-SOGS-Signature": base64.b64encode(
                _blinded_signature(sk, server_pk, ka, kA, message)
            ).decode(),
        },
        kA,
    )


def _http(base, path, *, method="GET", headers=None, body=None):
    """One plain-HTTP exchange against the in-network server. The URL host
    is constrained by check_base_url (lab in-network names and loopback
    only), so the urlopen target is not caller-controlled beyond that."""
    request = urllib.request.Request(
        base + path, data=body, headers=headers or {}, method=method
    )
    try:
        with _OPENER.open(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _get_json_blinded(ctx, path):
    headers, _ = blinded_headers(ctx["sk"], ctx["server_pk"], "GET", path)
    status, body = _http(ctx["base"], path, headers=headers)
    return status, json.loads(body)


def _check_pinned_source(ctx):
    import sogs

    assert sogs.__file__.startswith(
        "/opt/sogs/"
    ), f"running sogs is not the pinned baked source: {sogs.__file__}"
    print(f"PASS pinned-source-active ({sogs.__file__})")


def _check_capabilities(ctx):
    status, body = _http(ctx["base"], "/capabilities?required=sogs")
    assert status == 200, f"capabilities returned {status}"
    caps = json.loads(body)["capabilities"]
    assert "sogs" in caps, f"sogs capability missing: {caps}"
    print("PASS capabilities (sogs capability present)")


def _check_room_view(ctx):
    ctx["server_pk"] = fetch_server_pubkey(ctx["base"], ROOM_TOKEN)
    print("PASS room-view (join URL carries the server public key)")


def _check_blinded_room(ctx):
    ctx["sk"] = build_identity()
    status, room = _get_json_blinded(ctx, f"/room/{ROOM_TOKEN}")
    assert status == 200, f"blinded room read returned {status}"
    assert room["token"] == ROOM_TOKEN, room["token"]
    print("PASS blinded-room (blinded read accepted)")


def _check_poll_info(ctx):
    status, info = _get_json_blinded(ctx, f"/room/{ROOM_TOKEN}/pollInfo/0")
    assert status == 200, f"pollInfo returned {status}"
    assert info["token"] == ROOM_TOKEN and info["read"] and info["write"], info
    print("PASS poll-info (metadata poll accepted)")


def _check_post_message(ctx):
    data = f"medre-hardware-lab sogs probe {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}".encode()
    body = json.dumps(
        {
            "data": base64.b64encode(data).decode(),
            "signature": base64.b64encode(_blinded_post_signature(ctx, data)).decode(),
        }
    ).encode()
    headers, _ = blinded_headers(
        ctx["sk"], ctx["server_pk"], "POST", f"/room/{ROOM_TOKEN}/message", body
    )
    status, response = _http(
        ctx["base"],
        f"/room/{ROOM_TOKEN}/message",
        method="POST",
        headers={**headers, "Content-Type": "application/json"},
        body=body,
    )
    assert status == 201, f"message POST returned {status}: {response[:200]!r}"
    posted = json.loads(response)
    assert base64.b64decode(posted["data"]) == data, "posted text diverged"
    ctx["posted"] = posted
    ctx["posted_data"] = data
    print(f"PASS post-message (message {posted['id']} accepted)")


def _blinded_post_signature(ctx, data):
    a, k, ka, kA = _blinded_material(ctx["sk"], ctx["server_pk"])
    del k
    return _blinded_signature(ctx["sk"], ctx["server_pk"], ka, kA, data)


def _check_poll_round_trip(ctx):
    import sogs.utils

    seqno = int(ctx["posted"]["seqno"])
    status, updates = _get_json_blinded(
        ctx, f"/room/{ROOM_TOKEN}/messages/since/{seqno - 1}"
    )
    assert status == 200, f"messages since returned {status}"
    ours = [u for u in updates if u.get("id") == ctx["posted"]["id"]]
    assert ours, "posted message absent from the poll page"
    polled = sogs.utils.remove_session_message_padding(
        base64.b64decode(ours[0]["data"])
    )
    assert polled == ctx["posted_data"], "poll returned different message bytes"
    assert (
        ours[0].get("session_id") == ctx["posted"]["session_id"]
    ), "poll returned a different author"
    print("PASS poll-round-trip (posted bytes and author observed)")


def _check_cursor_settled(ctx):
    seqno = int(ctx["posted"]["seqno"])
    status, updates = _get_json_blinded(
        ctx, f"/room/{ROOM_TOKEN}/messages/since/{seqno}"
    )
    assert status == 200, f"settled cursor poll returned {status}"
    assert not [
        u for u in updates if u.get("id") == ctx["posted"]["id"]
    ], "own post reappeared behind its cursor"
    print("PASS cursor-settled (no own post behind the cursor)")


CHECKS = [
    Check("pinned-source-active", _check_pinned_source),
    Check("capabilities", _check_capabilities),
    Check("room-view", _check_room_view),
    Check("blinded-room", _check_blinded_room),
    Check("poll-info", _check_poll_info),
    Check("post-message", _check_post_message),
    Check("poll-round-trip", _check_poll_round_trip),
    Check("cursor-settled", _check_cursor_settled),
]


def main(argv):
    if len(argv) != 2:
        print(f"usage: {argv[0]} http://sogs:3030", file=sys.stderr)
        return 2
    ctx = {"base": check_base_url(argv[1])}
    try:
        for check in CHECKS:
            check.run(ctx)
    except (AssertionError, urllib.error.URLError) as failure:
        # A URLError is either an unreachable peer or the opener's redirect
        # refusal: both are lane failures, reported as any other.
        print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print(
        "PASS: SOGS lane serves the seeded room; blinded POST/POLL round trip; cursor settles"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
