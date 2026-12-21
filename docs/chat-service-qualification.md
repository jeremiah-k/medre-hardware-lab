# Discord, Telegram, and IRC qualification

Use this campaign to qualify one or more installed adapter wheels with
released MEDRE and the Matrix adapter. It runs a disposable local Synapse
server and uses the pinned Hikari and aiogram clients over loopback with
synthetic credentials. The provider fixtures model the HTTP and Gateway
responses needed for the route. No external bot account is needed. The
Telegram fixture checks `getUpdates` against the installed wheel version.
Released 0.3.x wheels must request only `message`. For 0.4.x the required
types are `message`, `edited_message` and `message_reaction`, in any order.
Missing, duplicate or extra types and unrecognized versions fail the check.

The IRC case additionally runs a disposable local ergo server (see
below); its provider side is a real pydle counterpart client, not a
fixture server.

## Prepare the wheels and environment

Select exact candidate revisions and build wheels from clean checkouts, or
use downloaded release wheels. Keep their full revisions and artifacts in
the private campaign directory. Use a separate Python environment from
the lab's regular Docker and hardware commands. Set at least one of
`DISCORD_WHEEL`, `TELEGRAM_WHEEL`, or `IRC_WHEEL` to an absolute wheel path.
Resolve the selected wheels together with the two released packages so an
incompatible candidate fails installation instead of silently replacing core.

```sh
CAMPAIGN="$PWD/.local/campaigns/chat-services"
install -d -m 700 "$CAMPAIGN"
python3.12 -m venv "$CAMPAIGN/venv"
PYTHON="$CAMPAIGN/venv/bin/python"

"$PYTHON" -m pip install "medre==0.4.0" "medre-adapter-matrix==0.4.0" \
    ${DISCORD_WHEEL:+"$DISCORD_WHEEL"} \
    ${TELEGRAM_WHEEL:+"$TELEGRAM_WHEEL"} \
    ${IRC_WHEEL:+"$IRC_WHEEL"}
"$PYTHON" -m pip check
```

Pull the digests used by the runner once. The runner uses the local image
IDs for the entire invocation.

```sh
docker pull matrixdotorg/synapse@sha256:673b4223c81a7634fd07d832b939a58f97081cfdaae7cdd2d1664cdcf7611b62
docker pull ergochat/ergo@sha256:cf50544214cf196d25913553a451b766101edce114b5e005a7c063da578851a7
MEDRE_CHAT_QUALIFICATION_PYTHON="$PYTHON" lab/chat-services/qualify.sh \
	--discord-wheel "$DISCORD_WHEEL"
```

Use `--telegram-wheel "$TELEGRAM_WHEEL"` for Telegram, or pass both flags
to qualify both wheels. The runner verifies each wheel's SHA-256 against
its installed distribution metadata and records those hashes, package
versions including the resolved `mindroom-nio` SDK, the lab revision,
runner hashes, and the Synapse image ID.
It records a failed verdict if Python optimization disables assertions.
Set `MEDRE_CHAT_SYNAPSE_IMAGE` to select a different local image for a
separate qualification.

## The IRC case

`--irc-wheel "$IRC_WHEEL"` qualifies the IRC adapter against a local
ergo server instead of a modeled provider. The runner generates a throwaway
CA, an ergo certificate chain for `localhost`/`127.0.0.1`, and a client
certificate into the private campaign directory, renders the network
configuration from the image's own `default.yaml`, and starts one
`medre-irc-ergo-*` container on an ephemeral loopback port. It exports
`SSL_CERT_FILE` with the campaign CA, which is how the route process is
made to trust the chain: pydle builds its TLS context with
`ssl.SSLContext(PROTOCOL_TLS_CLIENT)` and honors that variable.

The ergo accounts and channels are disposable and created at run time:
the fixture registers the bridge account (a long nick/user shape, so the
relay prefix arithmetic is exercised) and `medre_human` by NickServ
REGISTER over TLS and joins `#medre` and `#outside`. The route config
sets the adapter's `channels` allowlist to `#medre`, raises
`max_text_bytes` to the adapter's hard ceiling, and carries the SASL
PLAIN password only through `MEDRE_ADAPTER__IRC_BRIDGE__SASL_PASSWORD`.

The case proves the same wire boundary as the other providers, adapted to
IRC semantics:

- an inbound admission from `#medre` reaches the Matrix room
- a Matrix message is delivered to the channel and confirmed through the
  server-assigned `msgid` tag on the bridge's own echo (`echo-message`)
- a line in `#outside` stays unbridged
- a restart against the same SQLite store neither replays nor duplicates
- one bounded reconnect succeeds after the runner kills the bridge's
  connection with an oper KILL (the campaign generates the oper credential
  at bring-up; restarting the container is not an option because Docker
  rebinds the ephemeral host port)
- and the support bundle carries no credential.

Because IRC has no server-side redelivery, a repeated identical line is a
new message and is not treated as a duplicate; the no-replay check covers
the restart.

The runner then measures relay fidelity at the adapter's ceiling: Matrix
bodies of 400 and 440 bytes go out under a long bridge prefix, and the case
asserts that recipients receive exactly the adapter's ceiling-truncated
write — the adapter cuts prefix+body to its byte ceiling (so a 440-byte
body arrives shortened by the prefix length, by design), and the server
relays every byte the bridge wrote untouched.

Set `MEDRE_CHAT_QUALIFICATION_LOGLEVEL=DEBUG` to capture the wire log of
every client, the adapter included: the multiline `CAP LS 302`
negotiation, the redacted SASL exchange, each echoed line with its tags,
and the reconnect sequence, all with timestamps. After the run, the
campaign scans every file it wrote — logs, verdict, and the support
bundle — for the disposable SASL credential in all four wire forms (raw,
bare base64, NUL-prefixed base64, and the base64 SASL PLAIN payload) and
writes the occurrence counts to `credential-scan.json`; the counts must
be zero.

## The attachment cases

The Discord and Telegram cases additionally qualify the attachment route
through the same fixture servers. The route config enables the generic
attachment policy under a 64 KiB per-attachment ceiling and admits the
`message.file` canonical kind through the route policy, so the campaign
requires the 0.4.0 released pair: the policy section and the Matrix
adapter's media upload operation predate it.

Each selected provider proves one bounded transfer in each direction:

- An inbound media message (a Discord gateway message create carrying
  attachments, a Telegram document update) reaches the Matrix room as a
  media event exactly once, and the Synapse upload the event references
  carries the fixture's source bytes byte for byte. The admitted content
  reference is the source digest.
- A declaration past the configured ceiling admits descriptor-only: the
  stored event carries the stable `oversized` reason with no content
  reference, the provider's media source is never fetched, and no media
  event reaches the room.
- A Matrix media event routes to the provider through its real upload
  arm — Discord's multipart message upload, Telegram's `sendDocument`
  form — and the counterpart records the same bytes, with the relay
  attribution composing the media caption.

The Discord fixture serves each attachment's CDN body on a loopback route
the gateway payload declares, and models Discord's multipart message
upload (`payload_json` plus the `files[0]` part) beside its JSON text arm
under the same one-retry-after-503 contract. The Telegram fixture answers
`getFile` with the metadata and `file/bot<token>/<path>` download route
the Bot API hands out, records the `sendDocument` form upload, and still
refuses every unmodeled method.

## Read the result

Each adapter exchanges one message in both directions with an independent
Matrix account. The campaign checks the native handoff receipt, filters an
unlisted channel or topic, then restarts MEDRE against the same SQLite store
and verifies deduplication and fresh delivery. The support bundle is scanned
for the test credentials. Discord exercises one adapter-managed retry after
an HTTP 503 with the same nonce. Telegram verifies offsets for the delivered and
deliberately filtered updates and the exact destination topic. For Discord
and Telegram the verdict additionally records the attachment checks: the
media event observed once with byte identity in both directions, and the
descriptor-only oversize refusal.

The command prints a private directory under
`.local/campaigns/chat-services/`. Require a zero exit code, a passing
`verdict.json` for each selected route, and a passing `teardown.json`.
The Synapse container uses a unique ID, an ephemeral loopback port and
per-run state. The command removes that container and retains the private
evidence.

## Qualify the live providers before release

Use the same selected wheel and each adapter's setup guide with a dedicated
bot, a test channel or chat, a distinct unlisted destination where the bot
can receive, and a Matrix test room. Give the Discord bot Message Content
access and channel permissions. Configure Telegram group privacy so it can
read ordinary text, and use one poller with the existing webhook removed by
its deployment.

Send a distinct plain-text marker in each direction from human accounts.
Observe each marker once in the destination client and retain the native
handoff receipt. Send a different marker from the unlisted destination,
then a positive control from the listed destination. Confirm that only
the positive control reaches Matrix. Restart against the same SQLite state
and confirm no duplicate appears and a fresh message crosses the route.
Keep tokens in a private environment and record only redacted observations.

The loopback campaign proves SDK wire behavior and routing. The live pass
establishes provider permissions, connectivity and independent delivery.
