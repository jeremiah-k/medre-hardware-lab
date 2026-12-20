#!/usr/bin/env bash
# =============================================================================
# Scenario: medre-reactions
#
# Radio tapbacks consumed by the medre bridge, and the cross-mesh peer
# reaction re-bridge that carries the r15 regression class:
#
# Supported shape (owner ruling 2026-12-20): every (mesh, room) pair has
# exactly ONE bridge, so each room holds ONE copy of a message and a tapback
# produces EXACTLY ONE reaction claim in that room, authored by the bridge
# that owns that room's copy.
#
# For each mesh (AlphaLab with the plain key, BetaLab with the skin-tone
# modifier key):
#   1. A human Matrix text is seeded in the per-meshnet room; the medre
#      bridge (that room's owner) bridges it to radio; the medre bridge's
#      own packet id (P_m) is read from the medre bridge's state (outbound
#      native ref). The owning bridge's claim is the only claim in the room.
#   2. A radio tapback injected from the mesh's PEER node with reply_id=P_m
#      must produce a medre message.reacted event carrying:
#        * the EXACT relation key (byte-exact; skin-tone modifier preserved),
#        * a numeric radio-native target (hint target_native_ref
#          native_message_id == P_m, native_channel_id == "0"),
#        * the m.emote fallback rendering carrying the key verbatim.
#      The event must be corpus-valid under the medre installed schema
#      authority.
#   3. Same-mesh inertness: the local mmrelay (same meshnet as the medre bot)
#      must NOT re-bridge the medre reacted copy (no message_map row: rows
#      exist only after confirmed radio sends).
#   4. Claim placement, per variant (r15 fixes + the one-bridge-per-room
#      shape):
#      alpha - the mmrelay claim for this tapback lives in mmrelay-a's OWN
#        room (#lab-bridge, where its radio-echo copy of P_m lives), never
#        in the medre room; the far relay (relay-b) still bridges the peer
#        reacted event to the Beta mesh via the single kept #lab-alpha-ch0
#        -> Beta ch0 interop leg; the transmitted body must be the medre
#        event's authored body (stripped, no re-prefix by the far relay),
#        within the radio UTF-8 byte limit (<= mmrelay
#        DEFAULT_MESSAGE_TRUNCATE_BYTES == medre max_text_bytes == 227), as
#        a plain authored send (no reply_id), exactly once.
#      beta - the Beta tapback's second copy (relay-b's render of the seed)
#        lives in #lab-alpha-ch0, so relay-b authors its claim THERE - one
#        claim per room, each authored by that room's copy owner - and the
#        Alpha radio sees AT MOST the single well-formed crossing of that
#        claim (plain send, no reply binding), followed by silence; if
#        medre's matrix->radio suppression holds, the window records clean
#        silence instead. A window poisoned by transport drops proves
#        nothing and fails the scenario either way.
#
# Radio observation is on the FAR mesh's PEER node, armed before the tapback
# injection: the injection contends only the NEAR peer's client slot, the
# sniffer holds the far one (one-client-per-node rule).
# =============================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"
# shellcheck source=lib/medre_lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/medre_lib.sh"

require_rig
require_medre_bridge
resolve_rooms
[[ -n ${ROOM_BRIDGE_CH0_ID} ]] ||
	SC_SKIP "bridge room unresolved (provision the rig with the medre profile: lab/up.sh --with-medre)" \
		"publish ROOM_BRIDGE_CH0_ALIAS in lab/state/scenario.env (scenarios/README.md)"

SCENARIO="medre-reactions"
ALICE_TOKEN="$(lib_py mx_user.py token "${HUMAN_ALICE_LOCALPART}" | tr -d '"')"
BOB_TOKEN="$(lib_py mx_user.py token "${HUMAN_BOB_LOCALPART}" | tr -d '"')"
[[ -n ${ALICE_TOKEN} && ${ALICE_TOKEN} != "null" ]] ||
	SC_SKIP "no token for ${HUMAN_ALICE_LOCALPART}" \
		"the rig must provision @alice and publish LAB_TOKEN_ALICE (scenarios/README.md)"
[[ -n ${BOB_TOKEN} && ${BOB_TOKEN} != "null" ]] ||
	SC_SKIP "no token for ${HUMAN_BOB_LOCALPART}" \
		"the rig must provision @bob and publish LAB_TOKEN_BOB (scenarios/README.md)"

# run_case VARIANT ROOM SEED_LOCALPART MEDRE_DB LOCAL_MAP_DB INJECT_HOST
#          INJECT_PORT FAR_PEER_HOST FAR_PEER_PORT KEY
run_case() {
	local variant="$1" room_id="$2" seed_localpart="$3" mesh_db="$4"
	local local_map_db="$5" inject_host="$6" inject_port="$7"
	local far_host="$8" far_port="$9" key="${10}"
	local marker since_ms out event_id medre_packet=""
	local react_json react_id react_body match_line sniffed_text byte_count rows_count
	local sniff_record absence_verdict
	local relay_bot relay_room crossing_verdict silence_result silence_analysis

	marker="MEDRE-REACT-${variant}-$(SC_UID)"

	# --- Act 1: seed text bridged by both bridges -------------------------------
	capture out lib_py mx_user.py send "${seed_localpart}" "${room_id}" "${marker}"
	((SC_STATUS == 0)) || SC_FAIL "[${variant}] human seed send failed" "${out}"
	event_id="$(jq_get "${out}" event_id | tr -d '"')"

	# medre's own radio packet for the seed (outbound native ref in its
	# state; medre writes that ref moments after ingest, so the poll must
	# REQUIRE it instead of returning at first sight of the event).
	capture out medre_state_py events-for-native "${mesh_db}" "${event_id}" \
		--wait "${RADIO_WAIT_SECONDS}" --require-outbound-radio
	if ((SC_STATUS == 0)); then
		medre_packet="$(printf '%s' "${out}" | tools_exec python3 -c '
import json, re, sys
data = json.load(sys.stdin)
packets = []
for event in data.get("events", []):
    for ref in event.get("native_refs", []):
        if ref.get("direction") == "outbound" and re.fullmatch(
            r"[0-9]+", str(ref.get("native_message_id") or "")
        ):
            packets.append(str(ref["native_message_id"]))
print(packets[0] if packets else "")
')"
	fi
	[[ -n ${medre_packet} ]] ||
		SC_FAIL "[${variant}] medre state holds no outbound radio packet for the seed text (medre did not bridge it)" \
			"db=${mesh_db} matrix_event=${event_id} events=${out}"
	SC_PASS "[${variant}] seed text bridged; medre packet known from medre state" \
		"matrix_event=${event_id} medre_packet=${medre_packet} db=${mesh_db}"

	# --- Far-mesh sniffer armed BEFORE the tapback -------------------------------
	start_sniffer SNIFF "${far_host}" "${far_port}" \
		--timeout "$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))" \
		--expect-text "${key}"
	trap 'stop_sniffer "${SNIFF_PID}" "${SNIFF}"' EXIT

	# --- Act 2: radio tapback targeting the medre packet -------------------------
	since_ms="$(date +%s%3N)"
	capture out lib_py radio.py send-reaction "${inject_host}" "${inject_port}" \
		"${key}" "${medre_packet}"
	((SC_STATUS == 0)) || SC_FAIL "[${variant}] tapback injection failed" "${out}"
	SC_PASS "[${variant}] tapback injected against the medre packet" \
		"key=${key} target_packet=${medre_packet}"

	# --- medre reacted event -------------------------------------------------------
	capture react_json lib_py mx_events.py wait "${room_id}" \
		--sender "${MEDRE_BOT_MXID}" \
		--require-envelope --envelope-kind message.reacted \
		--relation-info reaction --native-ref-is-numeric --native-ref-channel "0" \
		--hint-target-msg-id "${medre_packet}" --hint-key-equals "${key}" \
		--since-ms "${since_ms}" --timeout "${MATRIX_WAIT_SECONDS}"
	((SC_STATUS == 0)) ||
		SC_FAIL "[${variant}] no medre reacted event with the exact key ${key} and numeric target ${medre_packet}" "${react_json}"
	react_id="$(jq_get "${react_json}" event.event_id | tr -d '"')"
	medre_assert_valid "${react_json}" "[${variant}] medre reacted event"
	local msgtype
	msgtype="$(jq_get "${react_json}" event.content.msgtype | tr -d '"')"
	[[ ${msgtype} == "m.emote" ]] ||
		SC_FAIL "[${variant}] medre radio-derived reaction must render as the m.emote fallback" "${react_json}"
	SC_PASS "[${variant}] medre emitted the exact reaction key with a numeric radio-native target" \
		"key=${key} target_packet=${medre_packet} event=${react_id}"

	# --- Claim placement: one claim per room, authored by the copy owner -----
	# Supported shape: the tapback's mmrelay claim lands in the room holding
	# MMRELAY's copy (relay-a: #lab-bridge; relay-b: #lab-alpha-ch0, the
	# cross-mesh room where it holds the Beta-side view) - never in the medre
	# room, where the medre claim is the only one.
	if [[ ${variant} == "alpha" ]]; then
		relay_bot="${BOT_A_MXID}"
		relay_room="${ROOM_BRIDGE_CH0_ID}"
	else
		relay_bot="${BOT_B_MXID}"
		relay_room="${ROOM_ALPHA_CH0_ID}"
	fi
	capture out lib_py mx_events.py wait "${relay_room}" \
		--sender "${relay_bot}" --body-contains "${key}" --msgtype "m.emote" \
		--since-ms "${since_ms}" --timeout "${MATRIX_WAIT_SECONDS}"
	((SC_STATUS == 0)) ||
		SC_FAIL "[${variant}] no mmrelay reaction claim in its own room ${relay_room} (the copy owner must author the claim there)" "${out}"
	SC_PASS "[${variant}] mmrelay authored its claim in the room holding its copy (${relay_room})" \
		"event=$(jq_get "${out}" event.event_id | tr -d '"') key=${key}"
	capture out lib_py mx_events.py scan "${room_id}" --since-ms "${since_ms}"
	if printf '%s' "${out}" | grep -q "\"sender\": \"${relay_bot}\""; then
		SC_FAIL "[${variant}] shared-room regression: a competing ${relay_bot} claim for the tapback appeared in the medre room ${room_id}" \
			"${out}" $'\n'"reacted_event=${react_id} key=${key}"
	fi
	SC_PASS "[${variant}] no competing claim in the medre room: exactly one claim per room" \
		"medre_room=${room_id} key=${key} medre_event=${react_id}"

	# --- Same-mesh inertness --------------------------------------------------------
	capture rows lib_py maps.py rows-for-event "${local_map_db}" "${react_id}"
	rows_count=$(jq_get "${rows}" 'rows' | grep -c '"meshtastic_id"' || true)
	((rows_count == 0)) ||
		SC_FAIL "[${variant}] local mmrelay re-bridged the medre reacted copy (map row written after a confirmed radio send)" \
			"db=${local_map_db} rows=${rows} reacted_event=${react_id}"
	SC_PASS "[${variant}] mmrelay peer copy inert on the origin mesh (no map row)" \
		"reacted_event=${react_id} db=${local_map_db}"

	# --- Far-mesh leg: per-variant expectation over the same sniffed window ---------
	# alpha: the kept #lab-alpha-ch0 -> Beta ch0 interop leg must still re-bridge
	# the peer reaction (no re-prefix, within the byte limit, plain send).
	# beta: the tapback's claims stay in their rooms - relay-b's claim lives in
	# #lab-alpha-ch0, medre's in #lab-beta-ch0 - so the Alpha air must see AT
	# MOST the single well-formed crossing of relay-b's claim (or clean
	# silence), never a growing echo; the sniffer record is the collected
	# evidence, never a skip.
	if [[ ${variant} == "beta" ]]; then
		# Wait out the full window: radio.py listen exits on the FIRST match
		# (the supported single crossing of relay-b's claim) or on its own
		# timeout record (clean silence when medre's matrix->radio
		# suppression holds); "packets_seen" prints either way.
		wait_until "$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS + 15))" \
			grep -q '"packets_seen"' "${SNIFF}" ||
			SC_FAIL "[${variant}] Alpha-air sniffer produced no window record (crossing unprovable)" \
				"sniffer log: $(cat "${SNIFF}")" $'\n'"reacted_event=${react_id} key=${key}"
		if grep -q '"match"' "${SNIFF}"; then
			# ONE crossing: relay-b's claim re-transmitted onto the Alpha air
			# by the #lab-alpha-ch0 owner (medre), as a plain authored send.
			match_line="$(grep -o '{"match":.*}' "${SNIFF}" | head -1)"
			crossing_verdict="$(printf '%s' "${match_line}" | tools_exec python3 -c '
import json, sys
payload = json.load(sys.stdin)
view = payload.get("match") or {}
text = view.get("text") or ""
key = sys.argv[1]
drops = payload.get("transport_drops") or []
problems = []
if view.get("reply_id") is not None:
    problems.append(
        f"crossing must relay as a plain authored send (reply_id={view.get(\"reply_id\")})"
    )
if key not in text:
    problems.append(f"exact key {key!r} missing from the crossing body")
print(json.dumps({
    "problems": problems,
    "text": text,
    "from_id": view.get("from_id"),
    "poisoned": bool(drops),
    "transport_drops": drops,
}))' "${key}")"
			printf '%s' "${crossing_verdict}" | grep -q '"poisoned": false' ||
				SC_FAIL "[${variant}] crossing window POISONED (the sniffer's transport dropped queued packets mid-window): the capture is not attributable evidence" \
					"verdict: ${crossing_verdict}" $'\n'"a dropped-queued-packet window cannot distinguish radio deliveries from packet loss; rerun on a quiet rig"
			printf '%s' "${crossing_verdict}" | grep -q '"problems": \[\]' ||
				SC_FAIL "[${variant}] malformed tapback crossing (must be the single plain-send re-bridge of the copy owner's claim)" \
					"verdict: ${crossing_verdict}" $'\n'"match: ${match_line}" $'\n'"reacted_event=${react_id} key=${key}"
			# At most ONE crossing: a follow-up silence window on the same air
			# must capture no further key-bearing packet (no second copy, no
			# loop-back; the collector arms after the sniffer released the
			# peer slot on its first-match exit).
			start_collector SILENCE "${far_host}" "${far_port}" \
				--timeout "${SNIFF_WAIT_SECONDS}" --contains "${key}"
			wait_until "$((SNIFF_WAIT_SECONDS + 10))" grep -q '"packets"' "${SILENCE}" ||
				SC_FAIL "[${variant}] silence window ended without a result" \
					"collector log: $(cat "${SILENCE}")"
			silence_result="$(collector_result "${SILENCE}")"
			silence_analysis="$(printf '%s' "${silence_result}" | tools_exec python3 -c '
import json, sys
data = json.load(sys.stdin)
key = sys.argv[1]
packets = data.get("packets", [])
hits = [p for p in packets if key in (p.get("text") or "")]
drops = data.get("transport_drops") or []
print(json.dumps({"hits": len(hits), "seen_total": data.get("seen_total"), "poisoned": bool(drops), "transport_drops": drops}))
' "${key}")"
			stop_collector "${SILENCE_PID}" "${SILENCE}"
			printf '%s' "${silence_analysis}" | grep -q '"poisoned": false' ||
				SC_FAIL "[${variant}] silence window POISONED: a dropped-queued-packet window cannot bound the crossing count" \
					"verdict: ${silence_analysis}" $'\n'"collector: ${silence_result}"
			printf '%s' "${silence_analysis}" | grep -q '"hits": 0' ||
				SC_FAIL "[${variant}] ring regression: a second key-bearing transmission followed the crossing (the copy is looping)" \
					"verdict: ${silence_analysis}" $'\n'"collector: ${silence_result}" $'\n'"reacted_event=${react_id} key=${key}"
			SC_PASS "[${variant}] single supported crossing: exactly one well-formed re-bridge of the copy owner's claim, then silence" \
				"key=${key} window=$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))s" \
				$'\n'"crossing: ${crossing_verdict}" $'\n'"silence: ${silence_analysis}" $'\n'"reacted_event=${react_id}"
		else
			sniff_record="$(grep '"packets_seen"' "${SNIFF}" | tail -1)"
			absence_verdict="$(printf '%s' "${sniff_record}" | tools_exec python3 -c '
import json, sys
record = json.load(sys.stdin)
key = sys.argv[1]
drops = record.get("transport_drops") or []
recent = record.get("packets_seen") or []
print(json.dumps({
    "timed_out": record.get("error") == "no matching packet on the sniffed stream",
    "armed_for_key": record.get("expect_text") == key,
    "recent_packets": len(recent),
    "recent_texts": [p.get("text") or "" for p in recent],
    "poisoned": bool(drops),
    "transport_drops": drops,
}))' "${key}")"
			printf '%s' "${absence_verdict}" | grep -q '"timed_out": true' ||
				SC_FAIL "[${variant}] Alpha sniffer record is not a completed zero-capture window" \
					"verdict: ${absence_verdict}" $'\n'"sniffer record: ${sniff_record}"
			printf '%s' "${absence_verdict}" | grep -q '"armed_for_key": true' ||
				SC_FAIL "[${variant}] Alpha sniffer was not armed for the reaction key (window record disagrees with the armed filter)" \
					"verdict: ${absence_verdict}" $'\n'"key=${key}"
			printf '%s' "${absence_verdict}" | grep -q '"poisoned": false' ||
				SC_FAIL "[${variant}] Alpha zero-capture window POISONED (the sniffer's transport dropped queued packets mid-window): the clean zero is not absence evidence" \
					"verdict: ${absence_verdict}" $'\n'"a dropped-queued-packet window cannot distinguish radio silence from packet loss; rerun on a quiet rig"
			SC_PASS "[${variant}] clean silence: the tapback claims stayed in their rooms and nothing crossed to the Alpha radio" \
				"key=${key} window=$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))s" \
				$'\n'"verdict: ${absence_verdict}" $'\n'"reacted_event=${react_id}"
		fi
	else
		if wait_until "$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))" grep -q '"match"' "${SNIFF}"; then
			match_line="$(grep -o '{"match":.*}' "${SNIFF}" | head -1)"
		else
			match_line=""
		fi
		[[ -n ${match_line} ]] ||
			SC_FAIL "[${variant}] far relay never bridged the medre peer reaction to its mesh" \
				"sniffer log: $(cat "${SNIFF}")" $'\n'"reacted_event=${react_id} key=${key}"

		# The m.emote fallback body legitimately CONTAINS double quotes
		# (reacted 🦄 to "<preview>") - extract via JSON (83b6869), never tr -d '"'.
		react_body="$(printf '%s' "${react_json}" | tools_exec python3 -c '
import json, sys
payload = json.load(sys.stdin)
print(payload.get("event", {}).get("content", {}).get("body") or "")')"
		sniff_verdict="$(printf '%s' "${match_line}" | tools_exec python3 -c "
import json, sys
payload = json.load(sys.stdin)
view = payload.get('match') or {}
text = view.get('text') or ''
medre_body = sys.argv[1]
key = sys.argv[2]
limit = int(sys.argv[3])
problems = []
if view.get('reply_id') is not None:
    problems.append(
        f'peer reaction must relay as a plain authored send (reply_id={view.get(\"reply_id\")})'
    )
n = len(text.encode('utf-8'))
if n > limit:
    problems.append(f'{n} UTF-8 bytes exceeds the radio limit {limit} (r15 byte-limit regression)')
stripped = medre_body.strip()
# No-re-prefix with truncation tolerance: the transmitted body equals the
# authored body OR is its radio-truncation (a prefix of the authored body
# within the byte limit) - the strict inequality alone would misjudge a
# legitimate truncation as a re-prefix.
truncated_ok = len(text.encode('utf-8')) <= limit and text and stripped.startswith(text)
if text != stripped and not truncated_ok:
    problems.append(
        'far relay re-prefixed or altered the authored peer body (r15 no-re-prefix regression):'
        f' sniffed={text!r} medre_body={stripped!r}'
    )
if key not in text:
    problems.append(f'exact key {key!r} missing from the transmitted body')
print(json.dumps({'problems': problems, 'sniffed': text, 'medre_body': stripped}))
" "${react_body}" "${key}" "${MEDRE_TRUNCATE_BYTES}")"
		printf '%s' "${sniff_verdict}" | grep -q '"problems": \[\]' ||
			SC_FAIL "[${variant}] far-mesh peer reaction re-bridge violates the r15 contract" \
				"verdict: ${sniff_verdict}" $'\n'"match: ${match_line}" $'\n'"medre reacted event: ${react_json}"

		byte_count="$(printf '%s' "${match_line}" | tools_exec python3 -c '
import json, sys
view = (json.load(sys.stdin).get("match") or {})
print(len((view.get("text") or "").encode("utf-8")))
')"
		SC_PASS "[${variant}] far relay bridged the peer reaction without re-prefixing, within the byte limit" \
			"sniffed_bytes=${byte_count} limit=${MEDRE_TRUNCATE_BYTES} medre_event=${react_id}" $'\n'"verdict: ${sniff_verdict}"
	fi

	stop_sniffer "${SNIFF_PID}" "${SNIFF}"
	trap - EXIT
}

# The alpha/beta cases are independent families: a case that fails (or cannot
# start) is recorded and its sibling still runs; the family verdict is decided
# once below (2026-12-20: beta used to be forfeited whenever alpha failed).
sc_family_case "alpha" -- run_case "alpha" "${ROOM_ALPHA_CH0_ID}" "${HUMAN_ALICE_LOCALPART}" \
	"${MEDRE_DB_A}" "${MAP_DB_A}" \
	"${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" \
	"${NODE_B_PEER_HOST}" "${NODE_B_PEER_PORT}" \
	"🦄"

sc_family_case "beta" -- run_case "beta" "${ROOM_BETA_CH0_ID}" "${HUMAN_BOB_LOCALPART}" \
	"${MEDRE_DB_B}" "${MAP_DB_B}" \
	"${NODE_B_PEER_HOST}" "${NODE_B_PEER_PORT}" \
	"${NODE_A_PEER_HOST}" "${NODE_A_PEER_PORT}" \
	"👍🏽"

SC_LOG "[${SCENARIO}] complete"
sc_family_finish
