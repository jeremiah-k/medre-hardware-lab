#!/usr/bin/env bash
# =============================================================================
# Scenario (wave-2 matrix qualification): native EDIT chain over the existing
# matrix leg - a second edit REPLACES again rather than duplicating
#
# Behavior under test (medre core #504 + matrix adapter #56 at the pins in
# sources.lock.json: medre 31cdb5bf, medre-adapter-matrix acd3125d; extends
# the single-edit probes r26/r2 to a two-edit chain):
#   * Alice m.replace-edits her own bridged Matrix message (standard edit
#     wire shape: m.new_content + m.relates_to rel_type m.replace).
#   * The matrix codec classifies MESSAGE_EDITED with an edit relation
#     (matched intent). radio-c AND lxmf0 declare edits="unsupported"
#     (capability_decision: unsupported -> skip), so every edit's canonical
#     event holds ZERO outbound native refs and the room stays clean.
#   * SECOND edit of the SAME event: the latest-edit aggregation moves to
#     the second edit (MSC2676: exactly ONE latest m.replace bundled under
#     unsigned."m.relations" on the original event, keyed by the full
#     rel_type - spec v1.7+ bundles are keyed by rel_type, so the edit
#     bundle key is "m.replace"), each edit event keeps exactly ONE edit
#     relation row, and nothing is duplicated on the wire or in the room.
#
# PASS = all of: seed bridged end to end (probe precondition); edit 1
# canonical message.edited (body B1, one edit relation, zero outbound refs);
# edit 2 canonical message.edited (body B2, one edit relation, zero outbound
# refs); the seed's Synapse-side latest-edit aggregation points at EDIT 2
# (not a duplicate of edit 1); room clean after each edit; MeshC silent
# across BOTH edit windows (sniffer armed BEFORE each edit, no match,
# transport not poisoned).
#
# NO RIG CHANGE NEEDED: the edit path is the existing matrix leg exactly as
# the r26/r2 probes prove it; no forward_typing route or new fake involved.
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

SCENARIO="matrix-native-edit"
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

# Canonical edit-state contract for ONE m.replace edit event (r26 probe
# shape, parameterized so both chain acts share it): kind message.edited,
# stored body = the m.new_content body, exactly one edit relation row, and
# zero outbound native refs (radio-c AND lxmf0 declare edits unsupported:
# designed capability skip - checked across ALL adapters at once).
assert_edit_canonical() { # EVENT_ID NEW_BODY LABEL
	local edit_event="$1" expected_body="$2" label="$3"
	capture _es medre_state_py events-for-native "${MEDRE_NORMAL_DB}" "${edit_event}" \
		--wait "${RADIO_WAIT_SECONDS}"
	((SC_STATUS == 0)) ||
		SC_FAIL "${label}: medre stored no canonical event for the matrix edit" \
			"edit_event=${edit_event} db=${MEDRE_NORMAL_DB}" $'\n'"state output: ${_es}"
	local verdict
	verdict="$(printf '%s' "${_es}" | tools_exec python3 -c '
import json, sys
data = json.load(sys.stdin)
events = data.get("events", [])
problems = []
if not events:
    problems.append("no canonical event for the edit event id")
for event in events:
    kind = event.get("event_kind")
    relations = event.get("relations") or []
    body_content = event.get("body_content") or {}
    body = body_content.get("body") if body_content.get("body") is not None else (event.get("payload") or {}).get("body")
    if kind != "message.edited":
        problems.append(f"event_kind={kind!r} != message.edited")
    if body != sys.argv[1]:
        problems.append(f"stored body={body!r} != the m.new_content body")
    edit_rels = [r for r in relations if r.get("relation_type") == "edit"]
    if len(edit_rels) != 1:
        problems.append(f"edit relation rows={len(edit_rels)} != 1")
    outbound = [
        ref for ref in event.get("native_refs", [])
        if ref.get("direction") == "outbound"
    ]
    if outbound:
        problems.append(f"outbound native refs exist: {outbound!r} (radio/lxmf declare edits unsupported: designed SKIP)")
print(json.dumps({"problems": problems, "events": events}))
' "${expected_body}")"
	printf '%s' "${verdict}" | grep -q '"problems": \[\]' ||
		SC_FAIL "${label}: canonical edit-state contract violated (kind/relation matching, payload from m.new_content, capability skip)" \
			"${verdict}"
}

# Room cleanliness: medre must not echo an edit (no malformed native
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
SEED_MARKER="W2E1-$(SC_UID)"
SINCE_SEED="$(date +%s%3N)"
capture out lib_py mx_user.py send "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" "${SEED_MARKER}"
((SC_STATUS == 0)) || SC_FAIL "seed send failed" "${out}"
SEED_EVENT="$(jq_get "${out}" event_id | tr -d '"')"

PACKET_C="$(medre_outbound_packet "${SEED_EVENT}")"
[[ -n ${PACKET_C} ]] || SC_FAIL "medre did not re-air the seed onto MeshC (probe precondition)" \
	"seed_event=${SEED_EVENT} db=${MEDRE_NORMAL_DB}"
SC_PASS "seed bridged end to end (probe precondition)" \
	"seed_event=${SEED_EVENT} medre_packet=${PACKET_C}"

# Convergence bound for the Synapse-side relation index (see the aggregation
# fetch below): the m.replace rows can lag the edits by minutes under the
# rig's bridge write load. Measured 2026-12-20: the bundled seed appeared
# within ~5.5min of the edits on every run (a 180s bound was exceeded once),
# so the default covers it with margin.
AGGREGATION_WAIT_SECONDS="${AGGREGATION_WAIT_SECONDS:-420}"

# =============================================================================
# Act 1 - FIRST edit of the seed (armed absence window #1).
# =============================================================================
BODY_1="W2E2-$(SC_UID) first edited body"
start_sniffer_checked SNIFF_C "${NODE_C_PEER_HOST}" "${NODE_C_PEER_PORT}" \
	--timeout "$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))" \
	--expect-text "${BODY_1}"
trap 'stop_sniffer "${SNIFF_C_PID:-}" "${SNIFF_C:-}"' EXIT

SINCE_EDIT_1="$(date +%s%3N)"
capture out lib_py mx_probe.py edit "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" \
	"${SEED_EVENT}" "${BODY_1}"
((SC_STATUS == 0)) || SC_FAIL "first edit send failed" "${out}"
EDIT_1_EVENT="$(jq_get "${out}" event_id | tr -d '"')"
SC_PASS "first edit (m.replace) sent" \
	"edit_1_event=${EDIT_1_EVENT} target=${SEED_EVENT}"

assert_edit_canonical "${EDIT_1_EVENT}" "${BODY_1}" "first edit"
SC_PASS "first edit: canonical message.edited + one edit relation + designed capability skip" \
	"edit_1_event=${EDIT_1_EVENT}"
assert_room_clean "${SINCE_EDIT_1}" "first edit"

SNIFF_MATCH="$(grep -o '{"match":.*}' "${SNIFF_C}" 2>/dev/null | head -1 || true)"
[[ -z ${SNIFF_MATCH} ]] ||
	SC_FAIL "the first edit body aired on MeshC (radio declares edits unsupported: designed skip violated)" \
		"${SNIFF_MATCH}"

# =============================================================================
# Act 2 - SECOND edit of the SAME event (armed absence window #2): replaces
# again rather than duplicating.
# =============================================================================
BODY_2="W2E3-$(SC_UID) second edited body"
start_sniffer_checked SNIFF_C "${NODE_C_PEER_HOST}" "${NODE_C_PEER_PORT}" \
	--timeout "$((MATRIX_WAIT_SECONDS + SNIFF_WAIT_SECONDS))" \
	--expect-text "${BODY_2}"

SINCE_EDIT_2="$(date +%s%3N)"
capture out lib_py mx_probe.py edit "${HUMAN_ALICE_LOCALPART}" "${ROOM_ID}" \
	"${SEED_EVENT}" "${BODY_2}"
((SC_STATUS == 0)) || SC_FAIL "second edit send failed" "${out}"
EDIT_2_EVENT="$(jq_get "${out}" event_id | tr -d '"')"
SC_PASS "second edit (m.replace) sent against the same seed" \
	"edit_2_event=${EDIT_2_EVENT} target=${SEED_EVENT}"

assert_edit_canonical "${EDIT_2_EVENT}" "${BODY_2}" "second edit"
SC_PASS "second edit: canonical message.edited with its own one edit relation (no duplicate relation rows)" \
	"edit_2_event=${EDIT_2_EVENT}"
assert_room_clean "${SINCE_EDIT_2}" "second edit"

# Synapse-side latest-edit aggregation (MSC2676): the seed's client-visible
# bundle must point at the SECOND edit exactly - one latest replace, moved
# on, not a duplicate. KEY SHAPE (spec-stable, Matrix spec v1.7+): the
# bundled aggregations live at unsigned."m.relations" KEYED BY REL_TYPE - the
# edit bundle is unsigned."m.relations"."m.replace" (spec section "Server-side
# aggregation of m.replace relationships"; upstream Synapse's own relation
# tests assert the same full-type key). An earlier revision of this check
# read the stripped key "replace" from the MSC2676 draft wording: on the
# pinned Synapse v1.167.1 the bundle is served IMMEDIATELY under "m.replace"
# (measured 2026-12-20 on a quiet standalone v1.167.1: both GET /event/{id}
# and GET /messages carried unsigned.m.relations["m.replace"].event_id ==
# the latest edit at the first read), so the stripped-key read looked exactly
# like a stale bundle while the server was healthy.
# The bundle is read from the /messages channel (mx_events.py fetch
# --via-messages): a stateless walk of the newest page, no sync-token
# juggling; /event/{id} carries the same bundle on this build.
# The /messages walk returns the seed the moment the page carries it; under
# the rig's bridge write load the m.replace relation ROWS can be indexed a
# couple of minutes after the edits land (measured 2026-12-20: event_relations
# held both rows within ~2min; a quiet room indexes instantly), and the bundle
# derives from those rows. The assertion therefore re-reads on a bounded
# cadence until the bundled seed appears - same assertion, same contract,
# instrument + convergence bound. A non-converged read FAILS with both facts
# stated (index state + last read) rather than passing silently.
aggregation_verdict() { # seed JSON on stdin; EDIT_2_EVENT as $1
	tools_exec python3 -c '
import json, sys
seed = json.load(sys.stdin)
edit_2 = sys.argv[1]
unsigned = seed.get("unsigned") or {}
relations = unsigned.get("m.relations")
replace = ((relations or {}).get("m.replace")) if isinstance(relations, dict) else None
if not isinstance(replace, dict):
    replace = {}
problems = []
if not replace:
    problems.append(
        "seed event carries no unsigned.m.relations.m.replace aggregation "
        "(MSC2676 latest-edit bundle absent; spec key is the full rel_type)"
    )
else:
    latest = replace.get("event_id")
    if latest != edit_2:
        problems.append(f"latest replace={latest!r} != the second edit {edit_2!r} (second edit must replace the first again)")
print(json.dumps({
    "problems": problems,
    "m_replace": replace,
    "fetched_event_id": seed.get("event_id"),
    "fetched_unsigned_keys": sorted((seed.get("unsigned") or {}).keys()),
}))
' "$1"
}

# PRIMARY assertion — the authoritative relation state (spec-stable /v1
# relations endpoint, which reads the relation index directly): the seed
# must carry EXACTLY the two edits, latest first (Synapse orders the chunk
# newest-first), i.e. the second edit is THE one latest replace and it
# replaced the first rather than duplicating it.
capture index_state lib_py mx_events.py relations "${ROOM_ID}" "${SEED_EVENT}" \
	--rel-type m.replace --timeout 30
((SC_STATUS == 0)) || SC_FAIL "could not read the seed's m.replace relations (spec-stable endpoint)" \
	"${index_state}"
index_verdict="$(printf '%s' "${index_state}" | tools_exec python3 -c '
import json, sys
state = json.load(sys.stdin)
chunk = state.get("chunk") or []
problems = []
if chunk != [sys.argv[1], sys.argv[2]]:
    problems.append(
        f"m.replace relation chunk={chunk!r} != [second_edit, first_edit] "
        "(expected exactly the two edits, latest first)"
    )
print(json.dumps({"problems": problems, "chunk": chunk}))
' "${EDIT_2_EVENT}" "${EDIT_1_EVENT}")"
printf '%s' "${index_verdict}" | grep -q '"problems": \[\]' ||
	SC_FAIL "latest-edit relation state violated (index)" "${index_verdict}"
SC_PASS "relation index carries exactly the two edits, latest first (second edit is THE latest replace)" \
	"${index_verdict}"

# SECONDARY assertion — the CLIENT-VISIBLE bundle (unsigned.m.relations.
# replace on the seed, what Matrix clients render): re-reads are SPACED on
# purpose. Measured 2026-12-20: during a scenario run this build serves a
# STALE serialization of the seed (empty bundle) for many minutes even
# though the relation index above already carries the rows — rapid re-reads
# never converged (420s at a 12s cadence), while the identical read after
# the run's quiet gap carried edit 2. The bound gives the derived view its
# observed convergence window; a non-converged read FAILS with both facts
# stated (index correct, client view stale) rather than passing silently.
verdict=""
AGGREGATION_DEADLINE=$(( $(date +%s) + AGGREGATION_WAIT_SECONDS ))
while (( $(date +%s) < AGGREGATION_DEADLINE )); do
	sleep 60
	capture seed_state lib_py mx_events.py fetch "${ROOM_ID}" "${SEED_EVENT}" \
		--timeout 10 --via-messages
	if ((SC_STATUS == 0)); then
		verdict="$(printf '%s' "${seed_state}" | aggregation_verdict "${EDIT_2_EVENT}")" || true
		printf '%s' "${verdict}" | grep -q '"problems": \[\]' && break
	fi
done
if [[ -n ${verdict} ]] && printf '%s' "${verdict}" | grep -q '"problems": \[\]'; then
	SC_PASS "client-visible latest-edit bundle converged to the second edit" "${verdict}"
else
	SC_FAIL "client-visible latest-edit bundle did not converge within ${AGGREGATION_WAIT_SECONDS}s (relation index state below; the bundle derives from the indexed relation rows, so the rows or the served bundle never carried the second edit within the bound)" \
		"${verdict:-(no read succeeded)}" $'\n'"index state: ${index_state}"
fi

# Wire absence for the SECOND edit, checked BEFORE the sniffer is stopped
# (stop_sniffer removes its capture file).
SNIFF_MATCH="$(grep -o '{"match":.*}' "${SNIFF_C}" 2>/dev/null | head -1 || true)"
[[ -z ${SNIFF_MATCH} ]] ||
	SC_FAIL "the second edit body aired on MeshC (designed skip violated)" "${SNIFF_MATCH}"

stop_sniffer "${SNIFF_C_PID}" "${SNIFF_C}"
trap - EXIT

SC_PASS "matrix-native-edit complete" \
	"both edits canonical, chain moved to the second edit, room and wire clean across both armed windows"
