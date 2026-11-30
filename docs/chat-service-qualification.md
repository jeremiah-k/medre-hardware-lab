# Discord and Telegram qualification

Use this campaign to qualify one or both installed adapter wheels with
released MEDRE and the Matrix adapter. It runs a disposable local Synapse
server and uses the pinned Hikari and aiogram clients over loopback with
synthetic credentials. The provider fixtures model the HTTP and Gateway
responses needed for the route. No external bot account is needed.

## Prepare the wheels and environment

Select exact candidate revisions and build wheels from clean checkouts, or
use downloaded release wheels. Keep their full revisions and artifacts in
the private campaign directory. Use a separate Python environment from
the lab's regular Docker and hardware commands.

```sh
CAMPAIGN="$PWD/.local/campaigns/chat-services"
install -d -m 700 "$CAMPAIGN"
python3.12 -m venv "$CAMPAIGN/venv"
PYTHON="$CAMPAIGN/venv/bin/python"

# Install the core and Matrix adapter, then each selected candidate wheel.
"$PYTHON" -m pip install "medre==0.3.0" "medre-adapter-matrix==0.3.0"
if [ -n "${DISCORD_WHEEL:-}" ]; then "$PYTHON" -m pip install "$DISCORD_WHEEL"; fi
if [ -n "${TELEGRAM_WHEEL:-}" ]; then "$PYTHON" -m pip install "$TELEGRAM_WHEEL"; fi
"$PYTHON" -m pip check
```

Pull the digest used by the runner once. The runner uses the local image ID
for the entire invocation.

```sh
docker pull matrixdotorg/synapse@sha256:673b4223c81a7634fd07d832b939a58f97081cfdaae7cdd2d1664cdcf7611b62
MEDRE_CHAT_QUALIFICATION_PYTHON="$PYTHON" lab/chat-services/qualify.sh \
  --discord-wheel "$DISCORD_WHEEL" --telegram-wheel "$TELEGRAM_WHEEL"
```

Pass one wheel flag to run only that adapter. Do not run with `python -O`
or `PYTHONOPTIMIZE`: the runner refuses optimized execution and writes a
failed verdict rather than silently disabling qualification assertions. The runner compares each
wheel's SHA-256 with the installed distribution's direct-install metadata.
It records those hashes, installed package versions, the lab revision, runner hashes and
Synapse image ID. Set `MEDRE_CHAT_SYNAPSE_IMAGE` to select a different local
image for a separate qualification.

## Read the result

Each adapter exchanges one message in both directions with an independent
Matrix account. The campaign checks the native handoff receipt, filters an
unlisted channel or topic, then restarts MEDRE against the same SQLite store
and verifies deduplication and fresh delivery. The support bundle is scanned
for the test credentials. Discord exercises one adapter-managed retry after
an HTTP 503 with the same nonce. Telegram verifies offsets for the delivered and
deliberately filtered updates and the exact destination topic.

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
