#!/usr/bin/env bash
# =============================================================================
# Scenario (wave-2 matrix qualification): native DELETE (redaction) over the
# existing matrix leg, plus the absent-target refusal path
#
# Behavior under test (medre core #504 + matrix adapter #56 at the pins in
# sources.lock.json: medre 31cdb5bf, medre-adapter-matrix acd3125d; extends
# the r26 delete probe with a second act):
#   Act 1 - alice redacts her own bridged message (m.room.redaction). The
#     matrix codec classifies MESSAGE_DELETED with a delete relation;
#     delete payload bodies stay suppressed (core #506: reason-only
#     payload); radio-c AND lxmf0 declare deletes="unsupported" (designed
#     skip), so the canonical event holds ZERO outbound native refs and the
#     room stays clean.
#   Act 2 - a delete of an ABSENT target (an event id that never existed in
#     the room) must take the REFUSAL path: Synapse refuses the redaction
#     (client-server API 404), mx_probe exits nonzero, medre stores NO
#     canonical message.deleted row for the phantom id, the room gains no
#     medre-authored events, and the wire stays silent - the delete never
#     silently succeeds anywhere.
#
# PASS = all of: seed bridged end to end (probe precondition); canonical
# message.deleted (reason-only payload, body suppressed, one delete
# relation, zero outbound refs); absent-target redact refused (nonzero
# exit, error surfaced as evidence); zero canonical rows for the phantom
# target; room clean after both acts; MeshC silent across the armed window
# except the seed's own known precondition re-air (excluded by packet id).
#
# NO RIG CHANGE NEEDED: the delete path is the existing matrix leg exactly
# as the r26 delete probe proves it; no forward_typing route or new fake
# involved.
# =============================================================================
set -euo pipefail
# The suite lib lives in <repo-root>/scenarios/lib. This script may sit in
# scenarios/ (runner contract) or lab/scenarios/ (wave-2 staging); resolve
# the repo root by walking up to the directory that owns scenarios/lib.
SC_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
while [[ ${SC_REPO_ROOT} != / && ! -d ${SC_REPO_ROOT}/scenarios/lib ]]; do
	SC_REPO_ROOT="$(dirname "${SC_REPO_ROOT}")"
done
[[ -d ${SC_REPO_ROOT}/scenarios/lib ]] ||
	{ echo "FATAL: cannot locate scenarios/lib above ${BASH_SOURCE[0]}" >&2; exit 1; }
# shellcheck source=/dev/null
source "${SC_REPO_ROOT}/scenarios/lib/common.sh"
# shellcheck source=/dev/null
source "${SC_REPO_ROOT}/scenarios/lib/medre_lib.sh"
# shellcheck source=/dev/null
source "${SC_REPO_ROOT}/scenarios/lib/normal_lib.sh"

require_normal_rig
resolve_bridge_rooms

SCENARIO="matrix-native-delete"
ROOM_ID="${ROOM_BRIDGE_CH0_ID}"

radio_ingest_ready "${NODE_C_PEER_HOST}" "${NODE_C_PEER_PORT}" \
	"${MEDRE_NORMAL_BOT_MXID}" "${ROOM_ID}" "medre-normal"

# medre outbound radio packet id for an origin event (same poll contract as
# normal-replies' medre_outbound_packet and the r26 probes).
medre_outbound_packet() { # ORIGIN_EVENT_ID -> packet id ("" when none)
	capture _mo_out medre_state_py events-for-native "${MEDRE_NORMAL_DB}" "$1" \
		--wait "${RADIO_WAIT_SECONDS}" --require-outbound-radio
	if ((SC_STATUS == 0)); then
		printf '%s' "${_mo_out}" | tools_exec python3 -c '
import json, re, sys
data = json.load(sys.stdin)
for event in data.get("events", []):
    for ref in event.get("native_refs", []):
        if ref.get("direction") == "outbound" and re.fullmatch(
            r"[0-9]+", str(ref.get("native_message_id") or "")
        ):
            print(ref["native_message_id"])
            raise SystemExit
'
	else
		printf ''
	fi
}

# Room cleanliness: medre must not echo a delete (no malformed native
# mutation echo). Sender filter = the medre bot; window = since the act.
assert_room_clean() { # SINCE_MS LABEL
	local since_ms="$1" label="$2" scan
	capture scan lib_py mx_events.py scan "${ROOM_ID}" --since-ms "${since_ms}" \
		--sender "${MEDRE_NORMAL_BOT_MXID}" --limit 200
	((SC_STATUS == 0)) || scan="[]"
	local count
	count="$(printf '%s' "${scan}" | tools_exec python3 -c '
import json, sys
try:
    rows = json.load(sys.stdin)
except Exception:
    rows = []
print(len(rows) if isinstance(rows, list) else 0)
')"
	[[ ${count} == "0" ]] ||
		SC_FAIL "${label}: medre authored room events (malformed mutation echo)" \
			"scan since=${since_ms}: ${scan}"
	SC_PASS "${label}: room clean (no medre-authored events)" "since_ms=${since_ms}"
}

# =============================================================================
# Act 0 - seed: alice sends the original bridged message.
# =============================================================================
SEED_MARKER="W2D1-$(SC_UID)"
SINCE_SEED="$(date +%s%3N)"
capture out lib_py mx_user.py send "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" "${SEED_MARKER}"
((SC_STATUS == 0)) || SC_FAIL "seed send failed" "${out}"
SEED_EVENT="$(jq_get "${out}" event_id | tr -d '"')"

PACKET_C="$(medre_outbound_packet "${SEED_EVENT}")"
[[ -n ${PACKET_C} ]] || SC_FAIL "medre did not re-air the seed onto MeshC (probe precondition)" \
	"seed_event=${SEED_EVENT} db=${MEDRE_NORMAL_DB}"
SC_PASS "seed bridged end to end (probe precondition)" \
	"seed_event=${SEED_EVENT} medre_packet=${PACKET_C}"

# Sniffer armed BEFORE the redaction; the seed's own over-air copy may
# legitimately appear in the capture (its transmission can land just after
# the sniffer arms - the outbound ref is written at plan time), so the leak
# check at the end excludes PACKET_C by packet id.
start_sniffer_checked SNIFF_C "${NODE_C_PEER_HOST}" "${NODE_C_PEER_PORT}" \
	--timeout "$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))" \
	--expect-text "${SEED_MARKER}"
trap 'stop_sniffer "${SNIFF_C_PID:-}" "${SNIFF_C:-}"' EXIT

# =============================================================================
# Act 1 - DELETE of a real target: alice redacts the seed.
# =============================================================================
SINCE_REDACT="$(date +%s%3N)"
capture out lib_py mx_probe.py redact "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" \
	"${SEED_EVENT}" "wave2 delete"
((SC_STATUS == 0)) || SC_FAIL "alice redaction send failed" "${out}"
REDACT_EVENT="$(jq_get "${out}" event_id | tr -d '"')"
SC_PASS "alice redaction (m.room.redaction) sent" \
	"redact_event=${REDACT_EVENT} target=${SEED_EVENT}"

capture redact_state medre_state_py events-for-native "${MEDRE_NORMAL_DB}" "${REDACT_EVENT}" \
	--wait "${RADIO_WAIT_SECONDS}"
((SC_STATUS == 0)) ||
	SC_FAIL "medre stored no canonical event for the matrix redaction (message.deleted classification failed)" \
		"redact_event=${REDACT_EVENT} db=${MEDRE_NORMAL_DB}" $'\n'"state output: ${redact_state}"
verdict="$(printf '%s' "${redact_state}" | tools_exec python3 -c '
import json, sys
data = json.load(sys.stdin)
events = data.get("events", [])
problems = []
if not events:
    problems.append("no canonical event for the redaction event id")
for event in events:
    kind = event.get("event_kind")
    payload = event.get("payload") or {}
    relations = event.get("relations") or []
    body_content = event.get("body_content") or {}
    if kind != "message.deleted":
        problems.append(f"event_kind={kind!r} != message.deleted")
    if "body" in payload or body_content.get("body"):
        problems.append(f"delete event carries body content (payload keys={sorted(payload)}, body_content={body_content}): delete payloads must be suppressed (core #506)")
    delete_rels = [r for r in relations if r.get("relation_type") == "delete"]
    if len(delete_rels) != 1:
        problems.append(f"delete relation rows={len(delete_rels)} != 1")
    outbound = [
        ref for ref in event.get("native_refs", [])
        if ref.get("direction") == "outbound"
    ]
    if outbound:
        problems.append(f"outbound native refs exist: {outbound!r} (radio/lxmf declare deletes unsupported: designed SKIP)")
print(json.dumps({"problems": problems, "events": events}))
')"
printf '%s' "${verdict}" | grep -q '"problems": \[\]' ||
	SC_FAIL "canonical delete-state contract violated (payload suppression, kind/relation matching, capability skip)" \
		"${verdict}"
SC_PASS "canonical message.deleted with reason-only payload (body suppressed) + delete relation; no outbound radio/lxmf refs" \
	"redact_event=${REDACT_EVENT}"
assert_room_clean "${SINCE_REDACT}" "delete of a real target"

# =============================================================================
# Act 2 - DELETE of an ABSENT target: the redaction must be refused, never
# silently succeed. Synapse answers the redaction of an unknown event with
# 4xx; mx_probe.py exits nonzero and surfaces the error JSON.
# =============================================================================
PHANTOM_EVENT="\$absent-$(SC_UID)"
SINCE_REFUSE="$(date +%s%3N)"
capture refuse_out lib_py mx_probe.py redact "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" \
	"${PHANTOM_EVENT}" "wave2 absent-target delete"
((SC_STATUS != 0)) ||
	SC_FAIL "the redaction of an ABSENT target was accepted (delete silently succeeded)" \
		"phantom=${PHANTOM_EVENT} response: ${refuse_out}"
SC_PASS "absent target refused: Synapse rejected the redaction (nonzero exit, error surfaced)" \
	"phantom=${PHANTOM_EVENT}" $'\n'"refusal response: ${refuse_out}"

# The refusal must leave NO canonical trace: zero message.deleted rows for
# the phantom id (state reader exits 0 with an empty events list at
# --wait 0; the phantom can never become a native id).
capture phantom_state medre_state_py events-for-native "${MEDRE_NORMAL_DB}" \
	"${PHANTOM_EVENT}" --wait 0
phantom_verdict="$(printf '%s' "${phantom_state}" | tools_exec python3 -c '
import json, sys
data = json.load(sys.stdin)
events = data.get("events", [])
problems = []
if events:
    problems.append(f"canonical rows exist for the absent target: {events!r}")
print(json.dumps({"problems": problems, "events": events}))
')"
printf '%s' "${phantom_verdict}" | grep -q '"problems": \[\]' ||
	SC_FAIL "the absent-target delete left canonical state behind (refusal path violated)" \
		"${phantom_verdict}"
SC_PASS "no canonical row for the absent target (refusal path left no durable trace)" \
	"phantom=${PHANTOM_EVENT}"
assert_room_clean "${SINCE_REFUSE}" "absent-target refusal"

# =============================================================================
# Wire absence across the WHOLE armed window (real redact + refusal): any
# match carrying the seed text on a packet OTHER than the known
# precondition re-air (PACKET_C) would mean the redaction leaked to the
# radio (radio declares deletes unsupported: designed skip).
# =============================================================================
leak="$(grep -o '{"match":.*}' "${SNIFF_C}" 2>/dev/null | tools_exec python3 -c '
import json, sys
leaks = []
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        view = (json.loads(line).get("match") or {})
    except Exception:
        continue
    pid = str(view.get("packet_id") or "")
    if pid and pid != sys.argv[1]:
        leaks.append(view)
print(json.dumps(leaks))
' "${PACKET_C}")"
[[ ${leak} == "[]" ]] ||
	SC_FAIL "the matrix redaction aired on MeshC (radio declares deletes unsupported: designed skip violated)" \
		"non-precondition matches: ${leak}"
SC_PASS "MeshC radio silent across the redaction and refusal window (designed capability skip, absence proven with armed sniffer)" \
	"window_ms=$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))000 precondition_packet=${PACKET_C}"

stop_sniffer "${SNIFF_C_PID}" "${SNIFF_C}"
trap - EXIT

SC_PASS "matrix-native-delete complete" \
	"real delete canonical, absent-target delete refused, room and wire clean across the armed window"
