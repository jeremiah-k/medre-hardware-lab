#!/usr/bin/env bash
# =============================================================================
# Scenario: normal-attachments
#
# THE ATTACHMENT/PLUGIN DELIVERY PROOF on the normal topology: against the
# LIVE MMRelay core plugins (map + telemetry + nodes + mesh_beacon), end to end
# through real MMRelay/Matrix/meshtasticd, in the plaintext bridge room AND the
# persistent encrypted stretch room.
#
# Rig contract exercised here (lab/up.sh --normal, generated configs):
#   * relay-a (generated mmrelay-a.yaml) maps #lab-bridge (ch0),
#     #lab-bridge-ch2 (ch2) and #lab-bridge-e2ee:lab.test (channel 0), and
#     activates core plugins `map` + `telemetry` + `nodes` + `mesh_beacon`
#     (`nodes` feeds the Act 1 position-ingestion observation).
#   * relay-b maps ONLY the two plaintext bridge rooms: mapping the e2ee room
#     on both relays would duplicate the radio-origin fanout (the
#     normal-fanout/parity exactly-once contract breaks), so relay-a-only
#     mapping is what makes one encrypted room exercisable.
#
# Acts:
#   0. Gates: normal rig + generated-config plugin activation + e2ee room
#      mapping (SKIP when the rig feature is absent; FAIL when relay-b ALSO
#      maps the e2ee room - a broken contract that poisons fanout evidence).
#   1. Seed: a-peer injects a POSITION_APP packet (per-run lat/lon derived
#      from the epoch, full precision so firmware position-precision
#      truncation cannot collapse the marker) and a TELEMETRY_APP packet
#      (time + battery/voltage/air_util_tx) so `!map` has a real node
#      location and the telemetry graph has real rows. Position ingestion is
#      proven before the command legs by relaying `!nodes` - the core plugin
#      reading the SAME meshtastic_client.nodes dict as `!map` - and
#      requiring this run's exact coordinate pair in the response; telemetry
#      ingestion is proven by polling relay-a's plugin_data table keyed on
#      the seed's unique timestamp.
#   2. Plaintext legs (#lab-bridge, human @alice): `@relay-a:lab.test !map`
#      and `@relay-a:lab.test !voltage` (core plugins default
#      require_bot_mention). Each must yield, within the bounded window:
#        * an m.room.message from relay-a with msgtype m.image, body/filename
#          (location.png for map, graph.png for telemetry), info.mimetype
#          image/png, a top-level mxc:// url and NO top-level `file`,
#        * the media downloadable via the AUTHENTICATED client media API with
#          PNG magic bytes (89504e47),
#        * a ✅ m.reaction on the COMMAND event (authored by alice, plaintext
#          - clearly distinguished from relay-a's own events by sender+type).
#   3. Encrypted leg (#lab-bridge-e2ee:lab.test, human @alice):
#      `@relay-a:lab.test !batteryLevel` must complete with a ✅ reaction on
#      the command event (plaintext m.reaction - matrix-nio does not
#      megolm-encrypt reactions), and an encrypted event from relay-a must be
#      observed in the command window carrying megolm fields (algorithm
#      m.megolm.v1.aes-sha2, ciphertext + session_id, NO top-level
#      url/msgtype). The megolm ciphertext is NOT claimed to be the command's
#      response: attributing it requires recipient decryption, which stays
#      excluded, so that observation is window-scoped. NO plaintext fallback
#      (no msgtype-m.image event from relay-a in the window) and no
#      decryption-failure/refusal lines appended to relay-a's log.
#   4. Mesh Beacon leg: a-peer injects a MESH_BEACON_APP channel offer on
#      MeshA. relay-a captures it, announces it in the plaintext bridge room
#      (the per-run beacon identity in the body pins THAT announcement) and
#      an encrypted event from relay-a is observed in the beacon window
#      (megolm shape only: the encrypted payload is not attributable to the
#      announcement without decryption, so the leg claims window-scoped
#      observation, not payload identity). `!beacons qr <id>` delivers a
#      mesh-beacon-<id>.png m.image attachment with the full PNG contract.
#
# Verdict policy: every leg runs; a leg failure FAILs the scenario with the
# evidence collected so far (the plugins' own ❌ refusal notices are captured
# into the failure evidence). Setup/precondition gaps SKIP neutrally with the
# exact rig requirement.
#
# Env keys: ROOM_BRIDGE_CH0_ALIAS, ROOM_BRIDGE_E2EE_ALIAS,
# MEDRE_QUEUE_LOG_A, NODE_A_PEER_HOST/PORT, MAP_DB_A, BOT_A_MXID,
# HUMAN_ALICE_LOCALPART (defaults in scenarios/config.env + lib/normal_lib.sh;
# rig overrides via lab/state/scenario.env).
# =============================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"
# shellcheck source=lib/medre_lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/medre_lib.sh"
# shellcheck source=lib/normal_lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/normal_lib.sh"

require_normal_rig
resolve_bridge_rooms

SCENARIO="normal-attachments"

# =============================================================================
# Act 0: generated-config gates (SKIP = rig feature absent; FAIL = broken)
# =============================================================================
GEN_A="${LAB_ROOT}/lab/state/config/mmrelay-a.yaml"
GEN_B="${LAB_ROOT}/lab/state/config/mmrelay-b.yaml"
[[ -f ${GEN_A} ]] ||
	SC_SKIP "no generated relay config at lab/state/config/mmrelay-a.yaml" \
		"REQUIREMENT FOR THE RIG: bring up the normal profile (lab/up.sh --normal) so the generated configs exist"
[[ -f ${GEN_B} ]] ||
	SC_SKIP "no generated relay config at lab/state/config/mmrelay-b.yaml" \
		"REQUIREMENT FOR THE RIG: bring up the normal profile (lab/up.sh --normal) so the generated configs exist"

# plugin_active FILE NAME: core plugin NAME has `active: true` under the
# top-level `plugins:` section of a generated mmrelay config.
plugin_active() {
	awk -v name="$2" '
		/^plugins:[[:space:]]*$/ { in_plugins = 1; in_plugin = 0; next }
		/^[A-Za-z_-]/ { in_plugins = 0; in_plugin = 0 }
		in_plugins && $0 ~ ("^  " name ":[[:space:]]*$") { in_plugin = 1; next }
		in_plugins && /^  [^ #]/ && $0 !~ ("^  " name ":[[:space:]]*$") { in_plugin = 0 }
		in_plugin && /^    active:[[:space:]]*true[[:space:]]*(#.*)?$/ { found = 1 }
		END { exit found ? 0 : 1 }
	' "$1"
}

# mapped_channel FILE ALIAS: meshtastic channel ALIAS is mapped to, or empty.
mapped_channel() {
	awk -v alias="$2" '
		index($0, ("id: \"" alias "\"")) > 0 { in_entry = 1; next }
		in_entry && /meshtastic_channel:/ {
			sub(/.*meshtastic_channel:[[:space:]]*/, "")
			print
			in_entry = 0
		}
	' "$1"
}

E2EE_ALIAS="${ROOM_BRIDGE_E2EE_ALIAS:-#lab-bridge-e2ee:lab.test}"
for plugin in map telemetry nodes mesh_beacon; do
	if ! plugin_active "${GEN_A}" "${plugin}"; then
		SC_SKIP "generated relay-a config does not activate the core ${plugin} plugin" \
			"checked: plugins.${plugin}.active in ${GEN_A}" $'\n'"REQUIREMENT FOR THE RIG: rerun lab/up.sh --normal so the generated mmrelay configs carry plugins.${plugin}: active: true (lab/config/mmrelay-a.yaml contract)"
	fi
done
SC_PASS "generated relay-a config activates core map + telemetry + nodes + mesh_beacon plugins" \
	"plugins.map.active=true plugins.telemetry.active=true plugins.nodes.active=true plugins.mesh_beacon.active=true in ${GEN_A}"

E2EE_CHANNEL_A="$(mapped_channel "${GEN_A}" "${E2EE_ALIAS}")"
if [[ -z ${E2EE_CHANNEL_A} ]]; then
	SC_SKIP "generated relay-a config does not map ${E2EE_ALIAS}" \
		"no matrix_rooms entry for ${E2EE_ALIAS} in ${GEN_A}" $'\n'"REQUIREMENT FOR THE RIG: rerun lab/up.sh --normal so relay-a's generated config maps the e2ee room onto channel 0"
fi
SC_PASS "generated relay-a config maps the e2ee room" \
	"${E2EE_ALIAS} -> channel ${E2EE_CHANNEL_A} in ${GEN_A}"

if [[ -n $(mapped_channel "${GEN_B}" "${E2EE_ALIAS}") ]]; then
	SC_FAIL "generated relay-b config ALSO maps ${E2EE_ALIAS} (contract broken)" \
		"mapping the e2ee room on both relays duplicates the radio-origin fanout and breaks normal-fanout/parity; REQUIREMENT: rerun lab/up.sh --normal (relay-b's generated config must map only #lab-bridge + #lab-bridge-ch2)" $'\n'"checked: ${GEN_B}"
fi
SC_PASS "relay-b maps the e2ee room NOWHERE (duplicate-fanout contract holds)" \
	"no matrix_rooms entry for ${E2EE_ALIAS} in ${GEN_B}"

[[ ${E2EE_CHANNEL_A} == "0" ]] ||
	SC_FAIL "relay-a maps the e2ee room onto channel ${E2EE_CHANNEL_A}, not 0" \
		"REQUIREMENT: the generated mmrelay-a.yaml maps ${E2EE_ALIAS} -> meshtastic_channel 0 (lab/up.sh --normal generation)"

if [[ -z ${ROOM_BRIDGE_E2EE_ID:-} ]]; then
	SC_FAIL "${E2EE_ALIAS} is mapped by relay-a but does not resolve in runtime.json" \
		"REQUIREMENT: provisioning must know the room (lab/tools/provision.py creates it; rerun provisioning if runtime.json is stale - it is idempotent)"
fi

ALICE_TOKEN="$(lib_py mx_user.py token "${HUMAN_ALICE_LOCALPART}" | tr -d '"')"
[[ -n ${ALICE_TOKEN} && ${ALICE_TOKEN} != "null" ]] ||
	SC_SKIP "no token for ${HUMAN_ALICE_LOCALPART}" \
		"the rig must provision @alice and publish LAB_TOKEN_ALICE (scenarios/README.md)"

ROOM_ID="${ROOM_BRIDGE_CH0_ID}"
ROOM_E2EE_ID="${ROOM_BRIDGE_E2EE_ID}"

# Readiness gate: mmrelay's startup drain drops inbound radio packets by
# design, so seed/act injections must wait for a steady-state bridge.
radio_ingest_ready "${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" \
	"${BOT_A_MXID}" "${ROOM_ID}" "relay-a"

# Byte offset of relay-a's queue log at scenario start: the end-of-run log
# scan only reads bytes appended during the scenario window (the state
# volume's log spans container generations).
LOG_A_OFFSET=""
LOG_A_OFFSET="$(tools_exec wc -c "${MEDRE_QUEUE_LOG_A}" 2>/dev/null | awk '{print $1}' || true)"

# =============================================================================
# Act 1: seed a real node location + real telemetry rows from the a-peer
# =============================================================================
# Per-run seed position: the map plugin renders from the meshtastic client's
# in-memory node DB, where a location retained from an earlier run (or from
# the node's persisted node DB replayed on client reconnect) would let !map
# succeed even if this run's position packet is lost. The seed coordinates
# are epoch-derived micro-degree offsets, so every run's location differs
# from every earlier run's. The marker strings are the meshtastic client's
# OWN float rendering of the transmitted micro-degrees (latitude_i * 1e-7,
# the exact expression the client stores), so the rendered response always
# matches the marker; the offset domains are coprime, making the pair unique
# per epoch second.
RUN_TICK="$(date +%s)"
# shellcheck disable=SC2016 # Child-language expression, not a host-shell read.
SEED_SPECS="$(python3 -c 'import sys; t = int(sys.argv[1]); lat_i = 520000000 + 1 + t % 99999; lon_i = 50000000 + 1 + (t // 99999) % 99997; print(str(lat_i * 1e-7), str(lon_i * 1e-7))' "${RUN_TICK}")"
SEED_LAT="${SEED_SPECS%% *}"
SEED_LON="${SEED_SPECS#* }"
SEED_PRECISION_BITS=32
SEED_BATTERY=84
SEED_VOLTAGE="4.08"
SEED_AIRTX="0.11"

capture out lib_py radio.py send-position "${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" \
	"${SEED_LAT}" "${SEED_LON}" --precision-bits "${SEED_PRECISION_BITS}"
((SC_STATUS == 0)) || SC_FAIL "position seed injection failed" "${out}"
SC_PASS "position seed injected on MeshA (node DB gains a real location for !map)" \
	"packet_id=$(jq_get "${out}" packet_id | tr -d '"') lat=${SEED_LAT} lon=${SEED_LON} precision_bits=${SEED_PRECISION_BITS} peer=${NODE_A_PEER_HOST}:${NODE_A_PEER_PORT}"

capture out lib_py radio.py send-telemetry "${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" \
	"${SEED_BATTERY}" --voltage "${SEED_VOLTAGE}" --air-util-tx "${SEED_AIRTX}"
((SC_STATUS == 0)) || SC_FAIL "telemetry seed injection failed" "${out}"
SEED_TELEMETRY_TIME="$(jq_get "${out}" telemetry.time | tr -d '"')"
SC_PASS "telemetry seed injected on MeshA" \
	"packet_id=$(jq_get "${out}" packet_id | tr -d '"') battery=${SEED_BATTERY} voltage=${SEED_VOLTAGE} air_util_tx=${SEED_AIRTX} peer=${NODE_A_PEER_HOST}:${NODE_A_PEER_PORT}"

# Bounded ingestion poll: relay-a's telemetry plugin must record the SEED in
# its plugin_data table (the graph's data source) before any command runs.
# --contains keys the poll on the seed's unique telemetry timestamp so stale
# rows from earlier runs can never satisfy it.
if [[ -z ${SEED_TELEMETRY_TIME} || ${SEED_TELEMETRY_TIME} == "null" ]]; then
	SC_FAIL "telemetry seed response missing telemetry.time" "${out}"
fi
capture out lib_py maps.py plugin-data "${MAP_DB_A}" telemetry --wait 60 \
	--contains "\"time\": ${SEED_TELEMETRY_TIME}"
if ((SC_STATUS != 0)) || ! printf '%s' "${out}" | grep -q "\"time\": ${SEED_TELEMETRY_TIME}" ||
	! printf '%s' "${out}" | grep -q "\"batteryLevel\": ${SEED_BATTERY}"; then
	SC_FAIL "relay-a telemetry plugin did not record the seed within 60s (graph would have no real rows)" \
		"plugin_data verdict: ${out}"
fi
# SEED_NODE_ID must come from the row that MATCHES this run's seed, never
# rows.0: the poll returns ALL plugin_data rows in insertion order and
# rows.0 is the primary node's bring-up background-telemetry row, so
# attributing rows.0 to the seed pointed the !nodes observation below at a
# node whose node DB carries no position ("No fields available"). The seed
# row lives under the a-peer, the node that transmitted it; the telemetry
# plugin accumulates a JSON ARRAY of per-node samples in data, with the
# seed sample (this run's unique time, battery 84) as one element.
capture seed_row tools_exec python3 -c '
import json, sys
payload = json.load(sys.stdin)
seed_time, seed_battery = sys.argv[1], int(sys.argv[2])

def is_seed_sample(sample):
    return (
        isinstance(sample, dict)
        and str(sample.get("time")) == seed_time
        and sample.get("batteryLevel") == seed_battery
    )

for row in payload.get("rows") or []:
    data = row.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            continue
    if isinstance(data, dict) and is_seed_sample(data) or (
        isinstance(data, list) and any(is_seed_sample(sample) for sample in data)
    ):
        print(row.get("meshtastic_id") or "")
        break
else:
    sys.exit(3)
' "${SEED_TELEMETRY_TIME}" "${SEED_BATTERY}" < <(printf '%s' "${out}")
if ((SC_STATUS != 0)) || [[ -z ${seed_row} ]]; then
	SC_FAIL "plugin_data has no row matching this run's seed (time=${SEED_TELEMETRY_TIME} battery=${SEED_BATTERY}); cannot attribute the seed node" \
		"plugin_data verdict: ${out}"
fi
SEED_NODE_ID="${seed_row}"
SC_PASS "telemetry seed ingested by relay-a (plugin_data row with the seed values)" \
	"db=${MAP_DB_A} node=${SEED_NODE_ID} expected_battery=${SEED_BATTERY} telemetry_time=${SEED_TELEMETRY_TIME}"

# Position-ingestion observation: the core nodes plugin reads the SAME
# meshtastic_client.nodes dict as the map plugin, and its response must
# render this run's exact coordinate pair (degree sign pins the rendered
# value, so a stale neighboring float rendering cannot match) before any
# command leg runs. A retained earlier-run location fails closed here.
NODES_SINCE="$(date +%s%3N)"
capture out lib_py mx_user.py send "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" \
	"${BOT_A_MXID} !nodes node_id ${SEED_NODE_ID} fields latitude,longitude"
((SC_STATUS == 0)) || SC_FAIL "node DB position observation send failed" "${out}"
capture out lib_py mx_events.py wait "${ROOM_ID}" \
	--sender "${BOT_A_MXID}" --event-type m.room.message \
	--body-contains "${SEED_LAT}°" --since-ms "${NODES_SINCE}" \
	--timeout "${MATRIX_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	SC_FAIL "relay-a's node DB does not carry this run's seeded position within ${MATRIX_WAIT_SECONDS}s (retained locations cannot satisfy the per-run coordinates)" \
		"wait verdict: ${out}" $'\n'"expected latitude=${SEED_LAT} longitude=${SEED_LON} node=${SEED_NODE_ID}"
fi
NODES_BODY="$(printf '%s' "${out}" | tools_exec python3 -c 'import json,sys; print(json.load(sys.stdin)["event"]["content"].get("body",""))')"
[[ ${NODES_BODY} == *"${SEED_LAT}°"* && ${NODES_BODY} == *"${SEED_LON}°"* ]] ||
	SC_FAIL "node DB response does not render this run's seeded coordinate pair" \
		"expected latitude=${SEED_LAT} longitude=${SEED_LON} node=${SEED_NODE_ID}" $'\n'"nodes response: ${NODES_BODY}"
SC_PASS "position seed ingested by relay-a (node DB renders this run's location)" \
	"latitude=${SEED_LAT} longitude=${SEED_LON} precision_bits=${SEED_PRECISION_BITS} node=${SEED_NODE_ID}"

# =============================================================================
# Shared assertion helpers
# =============================================================================
# Count only a valid, successful scan response. Missing or malformed matches
# must not be treated as evidence that plaintext was absent.
scan_match_count() {
	printf '%s' "$1" | tools_exec python3 -c '
import json, sys
matches = json.load(sys.stdin)["matches"]
if not isinstance(matches, list) or not all(isinstance(item, dict) for item in matches):
    raise ValueError("invalid scan result")
print(len(matches))'
}

# Megolm ciphertext is a string; a recipient-keyed Olm object is not evidence.
megolm_fields() {
	printf '%s' "$1" | tools_exec python3 -c '
import json, sys
content = json.load(sys.stdin)["event"]["content"]
if (content.get("algorithm") != "m.megolm.v1.aes-sha2"
    or not isinstance(content.get("ciphertext"), str)
    or not content["ciphertext"]
    or not isinstance(content.get("session_id"), str)
    or not content["session_id"]
    or any(key in content for key in ("url", "file", "msgtype", "body"))):
    raise ValueError("invalid Megolm content")
print(json.dumps({"algorithm": content["algorithm"], "session_id": content["session_id"], "has_ciphertext": True}))'
}

# wait_success_reaction ROOM_ID CMD_EVENT SINCE_MS LABEL
#   relay-a must react ✅ on the SCENARIO-AUTHORED command event (the command
#   is a plaintext m.room.message from @alice; relay-a's reactions/events are
#   from @relay-a - sender+type separate the two sides).
wait_success_reaction() {
	local room="$1" cmd_event="$2" since_ms="$3" label="$4" out key
	capture out lib_py mx_events.py wait "${room}" \
		--sender "${BOT_A_MXID}" --event-type m.reaction --relates-to "${cmd_event}" \
		--since-ms "${since_ms}" --timeout "${MATRIX_WAIT_SECONDS}"
	if ((SC_STATUS != 0)); then
		SC_FAIL "[${label}] no reaction from relay-a on the command event within ${MATRIX_WAIT_SECONDS}s" \
			"wait verdict: ${out}"
	fi
	if [[ $(jq_get "${out}" event.sender | tr -d '"') != "${BOT_A_MXID}" ]]; then
		SC_FAIL "[${label}] reaction on the command event is not from relay-a" "${out}"
	fi
	key="$(printf '%s' "${out}" | tools_exec python3 -c 'import json,sys; print(json.load(sys.stdin)["event"]["content"].get("m.relates_to", {}).get("key", ""))')"
	[[ ${key} == "✅" ]] ||
		SC_FAIL "[${label}] reaction on the command event is not ✅" \
			"key=${key}" $'\n'"reaction event: ${out}"
	SC_PASS "[${label}] relay-a reacted ✅ on the command event" \
		"command_event=${cmd_event} reaction_sender=$(jq_get "${out}" event.sender | tr -d '"') key=✅"
}

# assert_png_attachment IMG_JSON LABEL FILENAME
#   Full m.image contract for the PLAINTEXT room: msgtype m.image,
#   body/filename, info.mimetype image/png, top-level mxc:// url, NO
#   top-level `file`, and the media downloads via the AUTHENTICATED media
#   API with PNG magic bytes.
assert_png_attachment() {
	local img_json="$1" label="$2" filename="$3" mxc dl magic size
	[[ $(jq_get "${img_json}" event.content.msgtype | tr -d '"') == "m.image" ]] ||
		SC_FAIL "[${label}] response event is not m.image" "${img_json}"
	[[ $(jq_get "${img_json}" event.content.body | tr -d '"') == "${filename}" ]] ||
		SC_FAIL "[${label}] attachment body/filename is not ${filename}" "${img_json}"
	[[ $(jq_get "${img_json}" event.content.info.mimetype | tr -d '"') == "image/png" ]] ||
		SC_FAIL "[${label}] attachment info.mimetype is not image/png" "${img_json}"
	mxc="$(jq_get "${img_json}" event.content.url | tr -d '"')"
	[[ ${mxc} == mxc://* ]] ||
		SC_FAIL "[${label}] attachment has no top-level mxc:// url" "${img_json}"
	[[ $(jq_get "${img_json}" event.content.file) == "null" ]] ||
		SC_FAIL "[${label}] attachment carries a top-level encrypted file payload (leak shape)" "${img_json}"
	capture dl lib_py mx_user.py media-download "${HUMAN_ALICE_LOCALPART}" "${mxc}"
	((SC_STATUS == 0)) || SC_FAIL "[${label}] authenticated media download failed" "${dl}"
	magic="$(jq_get "${dl}" first_bytes_hex | tr -d '"')"
	size="$(jq_get "${dl}" size | tr -d '"')"
	[[ ${magic} == 89504e470d0a1a0a ]] ||
		SC_FAIL "[${label}] downloaded media is not a PNG (magic ${magic})" "${dl}"
	SC_PASS "[${label}] m.image attachment verified (fields + authenticated download + PNG magic)" \
		"filename=${filename} mxc=${mxc} size=${size} magic=${magic} mimetype=image/png"
}

# run_plaintext_leg LABEL COMMAND FILENAME
run_plaintext_leg() {
	local label="$1" cmd="$2" filename="$3"
	local since_ms out cmd_event notices
	since_ms="$(date +%s%3N)"
	capture out lib_py mx_user.py send "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" \
		"${BOT_A_MXID} ${cmd}"
	((SC_STATUS == 0)) || SC_FAIL "[${label}] ${cmd} send failed" "${out}"
	cmd_event="$(jq_get "${out}" event_id | tr -d '"')"
	SC_PASS "[${label}] command sent (bot-mention prefixed, plaintext room)" \
		"event=${cmd_event} body=${BOT_A_MXID} ${cmd} room=${ROOM_ID}"

	capture out lib_py mx_events.py wait "${ROOM_ID}" \
		--sender "${BOT_A_MXID}" --event-type m.room.message --msgtype m.image \
		--since-ms "${since_ms}" --timeout "${MATRIX_WAIT_SECONDS}"
	if ((SC_STATUS != 0)); then
		capture notices lib_py mx_events.py scan "${ROOM_ID}" \
			--sender "${BOT_A_MXID}" --body-contains "Cannot generate" \
			--since-ms "${since_ms}" --limit 50
		SC_FAIL "[${label}] no m.image from relay-a within ${MATRIX_WAIT_SECONDS}s" \
			"wait verdict: ${out}" $'\n'"plugin refusal notices in window: ${notices}"
	fi
	assert_png_attachment "${out}" "${label}" "${filename}"
	wait_success_reaction "${ROOM_ID}" "${cmd_event}" "${since_ms}" "${label}"
}

# =============================================================================
# Act 2: plaintext legs in #lab-bridge (full m.image validation + download)
# =============================================================================
run_plaintext_leg "map" "!map" "location.png"
run_plaintext_leg "voltage" "!voltage" "graph.png"

# =============================================================================
# Act 3: encrypted leg in #lab-bridge-e2ee (megolm delivery, no fallback)
#
# The megolm ciphertext cannot be attributed to the command without
# recipient decryption (excluded guarantee), so the leg's claims are split:
# completion of THIS command is proven by the ✅ reaction keyed on the
# command event id; the encrypted channel is proven by observing a megolm
# event from relay-a in the command window. The scenario never claims the
# observed ciphertext IS the command's response.
# =============================================================================
E2EE_LABEL="e2ee"
E2EE_COMMAND="!batteryLevel"
SINCE_E2EE="$(date +%s%3N)"
capture out lib_py mx_user.py send "${HUMAN_ALICE_LOCALPART}" "${ROOM_E2EE_ID}" \
	"${BOT_A_MXID} ${E2EE_COMMAND}"
((SC_STATUS == 0)) ||
	SC_FAIL "[${E2EE_LABEL}] command send failed (is @alice a member of the encrypted room? rerun provisioning - lab/tools/provision.py is idempotent)" \
		"${out}"
CMD_EVENT_E2EE="$(jq_get "${out}" event_id | tr -d '"')"
SC_PASS "[${E2EE_LABEL}] scenario-authored plaintext command sent into the encrypted room" \
	"event=${CMD_EVENT_E2EE} body=${BOT_A_MXID} ${E2EE_COMMAND} room=${ROOM_E2EE_ID} sender=@${HUMAN_ALICE_LOCALPART} (plaintext m.room.message - distinct from relay-a's megolm events)"

# Completion evidence first: the reaction is keyed on the command event id,
# so only a genuine reaction to THIS command can satisfy it.
wait_success_reaction "${ROOM_E2EE_ID}" "${CMD_EVENT_E2EE}" "${SINCE_E2EE}" "${E2EE_LABEL}"

capture enc lib_py mx_events.py wait "${ROOM_E2EE_ID}" \
	--sender "${BOT_A_MXID}" --event-type m.room.encrypted \
	--since-ms "${SINCE_E2EE}" --timeout "${MATRIX_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	capture leaked lib_py mx_events.py scan "${ROOM_E2EE_ID}" \
		--sender "${BOT_A_MXID}" --msgtype m.image \
		--since-ms "${SINCE_E2EE}" --limit 100
	SC_FAIL "[${E2EE_LABEL}] no encrypted event from relay-a observed in the command window within ${MATRIX_WAIT_SECONDS}s" \
		"wait verdict: ${enc}" $'\n'"plaintext m.image scan in window: ${leaked}"
fi
ENC_FIELDS="$(megolm_fields "${enc}")" ||
	SC_FAIL "[${E2EE_LABEL}] malformed encrypted event" "${enc}"
SC_PASS "[${E2EE_LABEL}] encrypted relay-a event observed in the command window is megolm (window-scoped observation; the ciphertext is not attributable to the command without recipient decryption)" \
	"fields=${ENC_FIELDS} command_event=${CMD_EVENT_E2EE} room=${ROOM_E2EE_ID}"

# Negative: no plaintext attachment fallback from relay-a in the window.
capture leaked lib_py mx_events.py scan "${ROOM_E2EE_ID}" \
	--sender "${BOT_A_MXID}" --msgtype m.image \
	--since-ms "${SINCE_E2EE}" --limit 100
((SC_STATUS == 0)) || SC_FAIL "[${E2EE_LABEL}] plaintext fallback scan failed" "${leaked}"
LEAK_COUNT="$(scan_match_count "${leaked}")" ||
	SC_FAIL "[${E2EE_LABEL}] invalid plaintext fallback scan result" "${leaked}"
((LEAK_COUNT == 0)) ||
	SC_FAIL "[${E2EE_LABEL}] plaintext m.image fallback leaked into the encrypted room" "${leaked}"
SC_PASS "[${E2EE_LABEL}] no plaintext m.image fallback from relay-a in the window" \
	"scanned room=${ROOM_E2EE_ID} since=${SINCE_E2EE} matches=${LEAK_COUNT}"

# =============================================================================
# Act 4: Mesh Beacon capture, announcement, and QR attachment
# =============================================================================
BEACON_NAME="Bcn$(date +%s | tail -c 6)$(printf '%02d' $(($$ % 100)))"
BEACON_MESSAGE="LABBEACON-$(date +%s)-$$"
BEACON_SINCE="$(date +%s%3N)"
capture out lib_py radio.py send-mesh-beacon "${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" \
	"${BEACON_NAME}" "${BEACON_MESSAGE}"
((SC_STATUS == 0)) || SC_FAIL "[mesh-beacon] MESH_BEACON_APP injection failed" "${out}"
SC_PASS "[mesh-beacon] channel offer injected on MeshA" \
	"packet_id=$(jq_get "${out}" packet_id | tr -d '"') name=${BEACON_NAME} message=${BEACON_MESSAGE} peer=${NODE_A_PEER_HOST}:${NODE_A_PEER_PORT}"

capture out lib_py mx_events.py wait "${ROOM_ID}" \
	--sender "${BOT_A_MXID}" --event-type m.room.message \
	--body-contains "${BEACON_NAME}" --since-ms "${BEACON_SINCE}" --timeout "${MATRIX_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	SC_FAIL "[mesh-beacon] no announcement from relay-a in ${ROOM_ID} within ${MATRIX_WAIT_SECONDS}s" \
		"wait verdict: ${out}"
fi
BEACON_BODY="$(printf '%s' "${out}" | tools_exec python3 -c 'import json,sys; print(json.load(sys.stdin)["event"]["content"].get("body",""))')"
[[ ${BEACON_BODY} == *"${BEACON_NAME}"* && ${BEACON_BODY} == *"${BEACON_MESSAGE}"* ]] ||
	SC_FAIL "[mesh-beacon] announcement body does not carry the beacon identity" "${BEACON_BODY}"
# shellcheck disable=SC2016 # Child-language regex syntax, not a host-shell read.
BEACON_ID="$(printf '%s' "${BEACON_BODY}" | tools_exec python3 -c 'import re,sys; m=re.search(r"Saved as `([0-9a-f]{8})`", sys.stdin.read()); print(m.group(1) if m else "")')"
[[ -n ${BEACON_ID} ]] ||
	SC_FAIL "[mesh-beacon] announcement missing saved record id" "${BEACON_BODY}"
SC_PASS "[mesh-beacon] relay-a announced the captured invitation" \
	"beacon_id=${BEACON_ID} room=${ROOM_ID} body=${BEACON_BODY}"

capture enc_beacon lib_py mx_events.py wait "${ROOM_E2EE_ID}" \
	--sender "${BOT_A_MXID}" --event-type m.room.encrypted \
	--since-ms "${BEACON_SINCE}" --timeout "${MATRIX_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	SC_FAIL "[mesh-beacon] no encrypted event from relay-a observed in the beacon window" \
		"wait verdict: ${enc_beacon}"
fi
BEACON_ENC_FIELDS="$(megolm_fields "${enc_beacon}")" ||
	SC_FAIL "[mesh-beacon] encrypted-room event is not valid megolm" "${enc_beacon}"
capture leaked_beacon lib_py mx_events.py scan "${ROOM_E2EE_ID}" \
	--sender "${BOT_A_MXID}" --body-contains "${BEACON_NAME}" \
	--since-ms "${BEACON_SINCE}" --limit 50
((SC_STATUS == 0)) || SC_FAIL "[mesh-beacon] plaintext announcement scan failed" "${leaked_beacon}"
BEACON_LEAK_COUNT="$(scan_match_count "${leaked_beacon}")" ||
	SC_FAIL "[mesh-beacon] invalid plaintext announcement scan result" "${leaked_beacon}"
((BEACON_LEAK_COUNT == 0)) ||
	SC_FAIL "[mesh-beacon] plaintext announcement leaked into the encrypted room" "${leaked_beacon}"
SC_PASS "[mesh-beacon] megolm event observed in beacon window; no matching plaintext announcement (window-scoped: the encrypted payload is not attributable to the announcement without decryption)" \
	"beacon_id=${BEACON_ID} fields=${BEACON_ENC_FIELDS} room=${ROOM_E2EE_ID}"

QR_SINCE="$(date +%s%3N)"
capture out lib_py mx_user.py send "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" \
	"${BOT_A_MXID} !beacons qr ${BEACON_ID}"
((SC_STATUS == 0)) || SC_FAIL "[mesh-beacon] !beacons qr send failed" "${out}"
capture qr lib_py mx_events.py wait "${ROOM_ID}" \
	--sender "${BOT_A_MXID}" --event-type m.room.message --msgtype m.image \
	--since-ms "${QR_SINCE}" --timeout "${MATRIX_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	SC_FAIL "[mesh-beacon] no QR attachment from relay-a within ${MATRIX_WAIT_SECONDS}s" \
		"wait verdict: ${qr}"
fi
assert_png_attachment "${qr}" "mesh-beacon-qr" "mesh-beacon-${BEACON_ID}.png"

# =============================================================================
# Act 5: relay-a log scan (bytes appended during the scenario window only)
# =============================================================================
if [[ -n ${LOG_A_OFFSET} ]]; then
	capture log_window tools_exec tail -c "+$((LOG_A_OFFSET + 1))" "${MEDRE_QUEUE_LOG_A}"
	((SC_STATUS == 0)) || SC_FAIL "cannot read relay-a log window" "${log_window}"
	LOG_HITS="$(printf '%s' "${log_window}" |
		grep -E 'Failed to decrypt|Unable to decrypt|cannot generate map|cannot generate graph' || true)"
	[[ -z ${LOG_HITS} ]] ||
		SC_FAIL "relay-a log shows decryption-failure/refusal lines in the scenario window" \
			"log=${MEDRE_QUEUE_LOG_A} from byte ${LOG_A_OFFSET}" $'\n'"${LOG_HITS}"
	SC_PASS "relay-a log clean across the whole scenario window (no decryption-failure/refusal lines)" \
		"log=${MEDRE_QUEUE_LOG_A} scanned from byte ${LOG_A_OFFSET} signatures=Failed to decrypt|Unable to decrypt|cannot generate map|cannot generate graph"
else
	SC_FAIL "cannot scan relay-a's log (offset unreadable)" \
		"log=${MEDRE_QUEUE_LOG_A} is not readable from lab-tools; REQUIREMENT: publish MEDRE_QUEUE_LOG_A in lab/state/scenario.env"
fi

SC_LOG "[${SCENARIO}] complete"
