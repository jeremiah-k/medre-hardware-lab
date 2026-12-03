#!/usr/bin/env bash
# =============================================================================
# Scenario: websocket-4001-reconnect
#
# OPT-IN scenario for the WebSocket qualification profile (compose profile
# `websocket`). It is deliberately NOT part of ALL_SCENARIOS, and it SKIPs
# (exit 2) whenever the profile, the transport pin, the firmware route or
# the certificate material is absent (each SKIP names which).
#
# WHAT IT PROVES
# --------------
# The single-slot eviction contract, end to end:
#   * a SECOND WebSocket client can take the radio's slot while the
#     qualification client holds it (the transient connects successfully);
#   * the displaced client observes the firmware's replacement close --
#     close code 4001 ("replaced by another client"), not a generic
#     failure;
#   * the transient yields cleanly (close 1000, no protocol debris);
#   * the displaced client reopens with the EXPLICIT connect() the
#     transport requires (it does not auto-reconnect after replacement);
#   * the reopened session transmits: the recovery marker is sniffed on
#     the PEER node's fromRadio stream.
# Everything runs over wss:// through the lab-CA TLS front, so the whole
# eviction path is exercised under genuine certificate verification.
#
# HOW THE EVICTION IS STAGED
# --------------------------
# Inside one ws-probe process: the primary (mtjk WebSocketInterface)
# completes its config handshake; a raw `websockets` transient connects to
# the same /api/v1/ws endpoint; the primary's reader observes the socket
# close and the transport records the 4001 close code (its failure detail
# names the replacement); the transient closes cleanly; the primary calls
# connect() until the retired reader thread allows the reopen, waits for
# the config handshake again, and sends the recovery marker.
#
# WHAT IT DOES NOT PROVE
# ----------------------
# Repeated eviction endurance (websocket-soak) and plain-delivery
# correctness (websocket-roundtrip).
#
# REQUIREMENT FOR THE RIG
# -----------------------
# Same as websocket-roundtrip.
# =============================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

SCENARIO="websocket-4001-reconnect"

require_ws_rig
ws_require_surface

SC_LOG "[${SCENARIO}] staging the 4001 eviction over wss://"
capture EVICTION ws_run evict "${WS_FRONT_HOST}" "${WS_FRONT_PORT}" \
	--peer-host "${WS_PEER_HOST}" --peer-port "${WS_PEER_PORT}" \
	--tls --ca /certs/ca.pem --server-name "${WS_SERVER_NAME}" \
	--stage-timeout "${RADIO_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	SC_FAIL "the 4001 eviction staging failed" "${EVICTION}"
fi

CLOSE_CODE="$(ws_json_get "${EVICTION}" observed_close_code)"
[[ ${CLOSE_CODE} == "4001" ]] ||
	SC_FAIL "the displaced client did not observe close code 4001" "${EVICTION}"

SC_PASS "slot eviction and recovery through the WebSocket transport" \
	"endpoint: $(ws_json_get "${EVICTION}" endpoint)" \
	"primary connected: $(ws_json_get "${EVICTION}" primary_connected)" \
	"evictor took the slot: $(ws_json_get "${EVICTION}" evictor_connected)" \
	"primary observed close code: ${CLOSE_CODE} ($(ws_json_get "${EVICTION}" primary_failure))" \
	"evictor yielded: $(ws_json_get "${EVICTION}" evictor_yielded)" \
	"explicit connect() reopened: $(ws_json_get "${EVICTION}" reconnected)" \
	"recovery send packet id: $(ws_json_get "${EVICTION}" recovery_packet_id)" \
	"recovery peer sniff packet id: $(ws_json_get "${EVICTION}" recovery_peer_sniff.packet_id)"
