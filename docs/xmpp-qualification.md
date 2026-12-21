# XMPP route qualification

Use this campaign to qualify the matrix-xmpp route with an installed
`medre-adapter-xmpp` candidate wheel, released MEDRE core and the Matrix
adapter (the 0.4.0 pairing the attachment rig qualified). It runs a
disposable local Synapse and a disposable local Prosody 13.0 server
over loopback with synthetic credentials, and a real slixmpp
counterpart client — the adapter's own SDK family — instead of a
fixture server. No external XMPP account is needed.

The five cases: text both directions over the MUC room, text both
directions over the direct peer, an inbound attachment (the counterpart
uploads through the server's HTTP file-share service, the route fetches
under its allowlist knob, and Matrix lands an `m.file` event whose
download matches the uploaded bytes), an outbound attachment (Matrix
media uploads through XEP-0363 on both routes and the counterpart
fetches the same bytes), and the negative SSRF case (see below). Every
reverse delivery is checked against the store's receipt rows, not just
the wire.

## Bring-up shape

The Prosody recipe starts from the xmpp adapter's own loopback proof
(`docs/protocol-design.md` in the adapter repository): the pinned
official image, a locally trusted certificate chain generated at run
time and never committed, runtime-registered disposable accounts, and a
real MUC component. Accounts are registered through `prosodyctl`
against the account store before the server starts; registration on the
server itself stays closed, as does server-to-server dialback, and
plaintext c2s is refused (`c2s_require_encryption = true`). The route
process and the counterpart both build their TLS contexts with the
default trust store, so `SSL_CERT_FILE` pointing at the campaign CA is
what makes the chain trusted, with hostname checks against the XMPP
domain retained — the IRC campaign's pattern.

The upload port is preallocated before any container exists: the
server's `http_external_url` must name the host-mapped upload port
inside `prosody.cfg.lua`, which is written before the container starts,
so an ephemeral mapping would be a chicken-and-egg. The mapped port is
the loopback host the route's `allowed_attachment_hosts` knob admits.
Prosody 13.0 implements XEP-0363 with `mod_http_file_share`, whose slot
responses carry the same `urn:xmpp:http:upload:0` `<put>/<get>` shape
slixmpp 1.18 consumes; the counterpart reads the slot response as raw
XML and refuses to upload unless both URLs name the preallocated
mapping.

## Prepare the wheels and environment

Select the exact candidate revision and build the wheel from a clean
checkout (the adapter primary carries foreign work in its working
tree). Resolve it together with released `medre==0.4.0`,
`medre-adapter-matrix==0.4.0`, and their SDK pins so an incompatible
candidate fails installation instead of silently replacing core. The
xmpp adapter requires Python 3.13 or newer.

```sh
CAMPAIGN="$PWD/.local/campaigns/xmpp"
install -d -m 700 "$CAMPAIGN"
python3.13 -m venv "$CAMPAIGN/venv"
PYTHON="$CAMPAIGN/venv/bin/python"

"$PYTHON" -m pip install "medre==0.4.0" "medre-adapter-matrix==0.4.0" \
    "$XMPP_WHEEL"
"$PYTHON" -m pip check
```

Pull the digests used by the runner once; the runner uses the local
image IDs for the entire invocation.

```sh
docker pull matrixdotorg/synapse@sha256:673b4223c81a7634fd07d832b939a58f97081cfdaae7cdd2d1664cdcf7611b62
docker pull prosodyim/prosody@sha256:529999c9e4f20cfa5040450530f219bb1723d6471b3b8299ce5e6c64a9f208a5
MEDRE_XMPP_QUALIFICATION_PYTHON="$PYTHON" MEDRE_XMPP_BRIDGE_PASSWORD=placeholder \
MEDRE_XMPP_PEER_PASSWORD=placeholder lab/xmpp/qualify.sh --help
```

Run the campaign with the candidate wheel:

```sh
MEDRE_XMPP_QUALIFICATION_PYTHON="$PYTHON" \
    lab/xmpp/qualify.sh --xmpp-wheel "$XMPP_WHEEL"
```

The runner verifies the wheel's SHA-256 against its installed
distribution metadata and records those hashes, the package versions
including the resolved slixmpp SDK, the lab revision, runner hashes,
and both server image IDs, all inside the private campaign directory.
It records a failed verdict if Python optimization disables assertions.
The disposable XMPP passwords are generated at bring-up and travel to
the runner through its environment; the route's own password override
is the only adapter credential field the route config carries.

## The negative SSRF case

The route config sets `allowed_attachment_hosts` to `127.0.0.1` only —
the designed operator knob, exercised exactly as an operator would; the
adapter's SSRF guard itself is untouched. The allowlist matches hosts,
not ports, so a non-allowlisted port on the allowlisted host would
still be permitted — that is the wrong shape to test. The case instead
uploads through a legitimate slot and sends the stanza with the slot
URL rewritten to `http://localhost:<port>/...`: a bare hostname that is
not on the allowlist but resolves to loopback. Decode admits the
descriptor, the fetch refuses the destination at resolution time, and
the event is admitted as a descriptor-only `fetch_exhausted`
message.file: the store holds the unavailable descriptor with no
content reference, no retained bytes appear for it, and Matrix never
sees media for that stanza.

## The receipt branch

A MUC reverse receipt that proves provider acceptance needs a
room-advertised `urn:xmpp:sid:0`: only the assigning room can attest
its stanza IDs, and the adapter records the room-issued ID as the
native message id only when its discovery saw that feature at join
time. Prosody 13.0 ships no bundled stanza-id module, so its rooms do
not advertise the feature; the campaign reads the room's disco features
at run time and records which branch it took. On a server that
advertises the feature, the MUC receipt row must carry the
room-issued ID; otherwise the direct peer carries the receipt case,
where the transport handoff always yields a native id. Either way the
receipt rows record the adapter's own confirmation claim
(`local_transport`): XMPP observations stay separate from the local
transport handoff, and the campaign asserts the rows the adapter
actually produces rather than importing another provider's
`remote_service` expectation.

## Read the result

The command prints a private directory under `.local/campaigns/xmpp/`.
Require a zero exit code, a passing `verdict.json` for all five cases,
zero occurrences in `credential-scan.json`, and a passing
`teardown.json` covering both containers. The Synapse and Prosody
containers use unique IDs, loopback ports (the upload port preallocated,
c2s ephemeral) and per-run state. The command removes both containers
and retains the private evidence.

Set `MEDRE_XMPP_QUALIFICATION_LOGLEVEL=DEBUG` to capture the wire log
of every client, adapter included: the STARTTLS negotiation, SCRAM
authentication, the MUC join, each slot request and upload, and the
OOB-referenced deliveries, all with timestamps. After the run, the
campaign scans every file it wrote — logs, verdict, and the support
bundle — for the disposable XMPP passwords (raw and base64) and the
generated CA key body, and writes the occurrence counts to
`credential-scan.json`; the counts must be zero.
