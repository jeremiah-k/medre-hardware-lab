#!/usr/bin/env bash
# =============================================================================
# Scenario: untrusted-forged-envelope
#
# The @untrusted user sends a room message that LOOKS like a relay-authored
# event: a valid-shaped medre.envelope plus native facts and relation claims,
# cloned from a REAL relay event fetched from the room. Claim-bearing events
# are admitted only from matrix.trusted_relays senders and are dropped at
# admission otherwise (the mmrelay #865 posture): an untrusted sender's
# relay-shaped event is never downgraded to ordinary text.
#
# Assertions (state/API only):
#   0. Trusted-sender contrast: the REAL relay-authored event the forgery
#      clones (same envelope shape, trusted sender) relays its visible text:
#      each relay's map gains a row keyed by the seed event id carrying only
#      that relay's local meshnet label, its own numeric radio packet id, and
#      the authored body.
#   1. The forged event is dropped: after a full radio wait window per relay,
#      neither relay's map gains a row keyed by the forged event id
#      (UNTRUSTED_EVENT_ID - the exact Matrix event id captured from the send
#      response).
#   2. No relay-authored room event carries the forged marker (provenance is
#      never re-emitted into the room).
#   3. No map row anywhere contains the forged meshnet label, sender name,
#      transport id, or cloned canonical event id.
#   4. Peer-observed radio absence: peer sniffers cover the whole claim
#      window on BOTH meshes and no packet carries the forged body - the
#      drop never relies on relay receipts alone.
# =============================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

require_rig
resolve_rooms

SCENARIO="untrusted-forged-envelope"
# Preflight: the untrusted account must be provisioned (mx_forge.py sends as
# @untrusted; its token is fetched inside that helper).
UNTRUSTED_TOKEN="$(lib_py lab_env_probe.py untrusted_token | tr -d '"')"
[[ -n ${UNTRUSTED_TOKEN} && ${UNTRUSTED_TOKEN} != "null" ]] ||
	SC_FAIL "untrusted account token missing from runtime.json"

# --- Act 1: obtain a REAL relay-authored event to clone the envelope from ----
SEED_MARKER="FORGE-SEED-$(SC_UID)"
SINCE_MS="$(date +%s%3N)"
capture out lib_py radio.py send-text "${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" "${SEED_MARKER}"
((SC_STATUS == 0)) || SC_FAIL "seed radio injection failed" "${out}"
capture seed_json lib_py mx_events.py wait "${ROOM_ALPHA_CH0_ID}" \
	--sender "${BOT_A_MXID}" --body-contains "${SEED_MARKER}" \
	--require-envelope --envelope-kind message.created --since-ms "${SINCE_MS}" \
	--timeout "${MATRIX_WAIT_SECONDS}"
((SC_STATUS == 0)) || SC_FAIL "no real relay event to clone" "${seed_json}"
SEED_EVENT_ID="$(jq_get "${seed_json}" event.event_id | tr -d '"')"
SC_PASS "captured a real relay-authored event as the forgery template" \
	"template_event=${SEED_EVENT_ID}"

# check_map_row SIDE ROWS LOCAL_MESHNET NEEDLE: every row carries only the
# local meshnet label, a numeric own-radio packet id, and the authored body.
check_map_row() {
	local side="$1" rows="$2" local_meshnet="$3" needle="$4"
	local meshnet packet_id text_ok
	meshnet=$(printf '%s' "${rows}" | tools_exec python3 -c '
import json, sys
rows = json.load(sys.stdin)["rows"]
meshnets = {str(r.get("meshtastic_meshnet")) for r in rows}
print(",".join(sorted(meshnets)))')
	[[ ${meshnet} == "${local_meshnet}" ]] ||
		SC_FAIL "[${side}] forged meshnet label leaked into the map" \
			"expected_only=${local_meshnet} found=${meshnet}"
	packet_id=$(printf '%s' "${rows}" | tools_exec python3 -c '
import json, sys
rows = json.load(sys.stdin)["rows"]
ids = [str(r.get("meshtastic_id")) for r in rows]
print(",".join(ids))')
	[[ ${packet_id} =~ ^[0-9]+(,[0-9]+)*$ ]] ||
		SC_FAIL "[${side}] forged packet id entered the map (meshtastic_id must be the relay's own radio packet)" \
			"meshtastic_id=${packet_id}"
	text_ok=$(printf '%s' "${rows}" | grep -c "${needle}" || true)
	((text_ok >= 1)) ||
		SC_FAIL "[${side}] map text is not the authored body" "${rows}"
}

# --- Assertion 0: the trusted sender's identical envelope relays -------------
capture seed_rows_a lib_py maps.py rows-for-event "${MAP_DB_A}" "${SEED_EVENT_ID}" --wait "${RADIO_WAIT_SECONDS}"
((SC_STATUS == 0)) || SC_FAIL "relay A did not map the trusted seed event's visible text" "${seed_rows_a}"
capture seed_rows_b lib_py maps.py rows-for-event "${MAP_DB_B}" "${SEED_EVENT_ID}" --wait "${RADIO_WAIT_SECONDS}"
((SC_STATUS == 0)) || SC_FAIL "relay B did not map the trusted seed event's visible text" "${seed_rows_b}"
check_map_row "A" "${seed_rows_a}" "${MESHNET_A}" "${SEED_MARKER}"
check_map_row "B" "${seed_rows_b}" "${MESHNET_B}" "${SEED_MARKER}"
SC_PASS "trusted-sender contrast: the same envelope shape relays visible text with local attribution" \
	"A_rows=${seed_rows_a}" $'\n'"B_rows=${seed_rows_b}"

# --- Act 2: @untrusted sends the forged event ---------------------------------
# The forged body is deterministic ("FORGED-<uid>", mx_forge.py sends the
# marker as the body), so the peer sniffers arm BEFORE the forgery. Their
# window must outlast every phase the radio-absence verdict vouches for:
# the two full radio waits (assertion 1), the settle + room scans + the
# per-label map-text checks (assertions 2-3), and the verdict await itself
# (assertion 4). A window that expired mid-checklist would still print a
# no-match verdict, but for less than the checklist it claims to cover, so
# the margin over those known waits is SNIFF_WAIT_SECONDS (the same margin
# every other scenario adds) rather than a bare constant. If either relay
# downgraded the event to text, its transmission is the evidence the
# sniffers would catch.
FORGED_BODY_EXPECTED="FORGED-$(SC_UID)"
CLAIM_WINDOW=$((RADIO_WAIT_SECONDS * 2 + SETTLE_SECONDS + SNIFF_WAIT_SECONDS))
SNIFF_A="" SNIFF_B=""
start_sniffer SNIFF_A "${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" \
	--timeout "${CLAIM_WINDOW}" --expect-text "${FORGED_BODY_EXPECTED}"
start_sniffer SNIFF_B "${NODE_B_PEER_HOST}" "${NODE_B_PEER_PORT}" \
	--timeout "${CLAIM_WINDOW}" --expect-text "${FORGED_BODY_EXPECTED}"
trap 'stop_sniffer "${SNIFF_A_PID:-}" "${SNIFF_A:-}"; stop_sniffer "${SNIFF_B_PID:-}" "${SNIFF_B:-}"' EXIT

capture forge_json lib_py mx_forge.py "${ROOM_ALPHA_CH0_ID}" "${seed_json}" "${FORGED_BODY_EXPECTED}"
((SC_STATUS == 0)) || SC_FAIL "forged send failed" "${forge_json}"
FORGED_EVENT_ID="$(jq_get "${forge_json}" event_id | tr -d '"')"
FORGED_BODY="$(jq_get "${forge_json}" body | tr -d '"')"
FORGED_CANONICAL_ID="$(jq_get "${forge_json}" cloned_canonical_event_id | tr -d '"')"
FORGED_MESHNET="$(jq_get "${forge_json}" forged_meshnet | tr -d '"')"
FORGED_SENDER_NAME="$(jq_get "${forge_json}" forged_sender | tr -d '"')"
FORGED_TRANSPORT="$(jq_get "${forge_json}" forged_transport | tr -d '"')"
[[ ${FORGED_BODY} == "${FORGED_BODY_EXPECTED}" ]] ||
	SC_FAIL "forged body drifted from the sniffed marker" \
		"expected=${FORGED_BODY_EXPECTED} sent=${FORGED_BODY}"
SC_PASS "@untrusted sent a relay-shaped event (UNTRUSTED_EVENT_ID captured)" \
	"event_id=${FORGED_EVENT_ID} forged_meshnet=${FORGED_MESHNET} forged_sender=${FORGED_SENDER_NAME} forged_transport=${FORGED_TRANSPORT} cloned_canonical_event_id=${FORGED_CANONICAL_ID}"

# --- Assertion 1: the forged event is dropped, not downgraded to text --------
# Each wait is a full radio wait window: the absence is only evidence after
# the relays had the whole window to (wrongly) map the visible text. And an
# exhausted wait is only absence when the map was readable the whole time:
# maps.py also prints rows:[] + waited:true when every poll hit a sqlite
# error, carrying the sqlite message in "error" instead of the timeout
# reason — treating a broken map as absence would pass this assertion
# without ever checking it. Each relay requires both facts.
require_waited_out_absence() {
	local side="$1" payload="$2" rows reason
	rows="$(jq_get "${payload}" 'rows')"
	reason="$(jq_get "${payload}" 'error' | tr -d '"')"
	[[ ${rows} == "[]" && ${reason} == "timed out waiting for map row" ]] ||
		SC_FAIL "relay ${side}'s empty-map wait is not absence evidence (timeout reason required, a map-read error is a failure)" \
			"rows=${rows}" $'\n'"error=${reason}" $'\n'"payload=${payload}"
}
capture rows_a lib_py maps.py rows-for-event "${MAP_DB_A}" "${FORGED_EVENT_ID}" --wait "${RADIO_WAIT_SECONDS}"
require_waited_out_absence A "${rows_a}"
capture rows_b lib_py maps.py rows-for-event "${MAP_DB_B}" "${FORGED_EVENT_ID}" --wait "${RADIO_WAIT_SECONDS}"
require_waited_out_absence B "${rows_b}"
SC_PASS "untrusted claim-bearing event dropped: no map row keyed by the forged event id on either relay" \
	"A_wait=${RADIO_WAIT_SECONDS}s" "B_wait=${RADIO_WAIT_SECONDS}s"

# --- Assertion 2: no provenance adoption in the room ---------------------------
sleep "${SETTLE_SECONDS}"
capture out lib_py mx_events.py scan "${ROOM_ALPHA_CH0_ID}" \
	--since-ms "${SINCE_MS}" --sender "${BOT_A_MXID}" --body-contains "${FORGED_BODY}"
matches_a=$(jq_get "${out}" 'matches' | grep -c '"event_id"' || true)
capture out lib_py mx_events.py scan "${ROOM_ALPHA_CH0_ID}" \
	--since-ms "${SINCE_MS}" --sender "${BOT_B_MXID}" --body-contains "${FORGED_BODY}"
matches_b=$(jq_get "${out}" 'matches' | grep -c '"event_id"' || true)
((matches_a == 0 && matches_b == 0)) ||
	SC_FAIL "a relay re-emitted the forged content into the room" "A=${matches_a} B=${matches_b}"
SC_PASS "no relay-authored room event carries the forged marker"

# --- Assertion 3: forged claims never entered any map ---------------------------
for label in "${FORGED_CANONICAL_ID}" "${FORGED_MESHNET}" "${FORGED_SENDER_NAME}" "${FORGED_TRANSPORT}"; do
	[[ -n ${label} ]] || continue
	capture out lib_py maps.py rows-for-text "${MAP_DB_A}" "${label}"
	count_a=$(jq_get "${out}" 'rows' | grep -c '"meshtastic_id"' || true)
	capture out lib_py maps.py rows-for-text "${MAP_DB_B}" "${label}"
	count_b=$(jq_get "${out}" 'rows' | grep -c '"meshtastic_id"' || true)
	((count_a == 0 && count_b == 0)) ||
		SC_FAIL "forged claim '${label}' leaked into a message map" "A=${count_a} B=${count_b}"
done
SC_PASS "no forged metadata in either relay's message map" \
	"checked=${FORGED_CANONICAL_ID},${FORGED_MESHNET},${FORGED_SENDER_NAME},${FORGED_TRANSPORT}"

# --- Assertion 4: peer-observed radio absence across the claim window ----------
# The sniffer windows close on their own deadlines; wait for the verdict
# JSONs, then require the no-match timeout verdict from each (a match line
# is the failure evidence; an empty file means the sniffer never armed).
wait "${SNIFF_A_PID}" 2>/dev/null || true
wait "${SNIFF_B_PID}" 2>/dev/null || true
sniff_a="$(cat "${SNIFF_A}")"
sniff_b="$(cat "${SNIFF_B}")"
if printf '%s' "${sniff_a}" | grep -q '"match"'; then
	SC_FAIL "relay A transmitted a radio packet carrying the forged body" "${sniff_a}"
fi
if printf '%s' "${sniff_b}" | grep -q '"match"'; then
	SC_FAIL "relay B transmitted a radio packet carrying the forged body" "${sniff_b}"
fi
printf '%s' "${sniff_a}" | grep -q 'no matching packet on the sniffed stream' ||
	SC_FAIL "sniffer A window ended without an absence verdict" "${sniff_a}"
printf '%s' "${sniff_b}" | grep -q 'no matching packet on the sniffed stream' ||
	SC_FAIL "sniffer B window ended without an absence verdict" "${sniff_b}"
SC_PASS "peer sniffers covered the whole claim window; no radio packet carried the forged body" \
	"A_sniff=${sniff_a}" $'\n'"B_sniff=${sniff_b}"

SC_LOG "[${SCENARIO}] complete"
