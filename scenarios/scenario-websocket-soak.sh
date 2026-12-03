#!/usr/bin/env bash
# =============================================================================
# Scenario: websocket-soak
#
# OPT-IN scenario for the WebSocket qualification profile (compose profile
# `websocket`). It is deliberately NOT part of ALL_SCENARIOS, and it SKIPs
# (exit 2) whenever the profile, the transport pin, the firmware route or
# the certificate material is absent (each SKIP names which).
#
# WHAT IT PROVES
# --------------
# Endurance of the WebSocket PhoneAPI session under a BOUNDED load, which
# is exactly what a soak can reveal here:
#   * keepalive endurance: the session idles between rounds (the firmware
#     idles a WebSocket client out after long silence) and must stay usable
#     across every round;
#   * reconnect-after-4001 endurance: every WS_SOAK_EVERY-th round stages
#     the single-slot eviction with a transient client, requires the 4001
#     replaced close, and reopens with the explicit connect();
#   * steady delivery: every round does a full two-direction round trip
#     (WebSocket send sniffed on the PEER node, peer injection received on
#     the session), with the maximum round-trip latency recorded.
# Everything runs over wss:// through the lab-CA TLS front.
#
# BOUNDS (contract defaults in scenarios/config.env; rig overrides win):
#   WS_SOAK_ROUNDS (6) rounds, WS_SOAK_INTERVAL (10s) idle between rounds,
#   an eviction every WS_SOAK_EVERY (3) rounds, and a hard WS_SOAK_DEADLINE
#   (300s): the client stops at the deadline and reports what it finished,
#   so the scenario can never run away.
#
# WHAT IT DOES NOT PROVE
# ----------------------
# Multi-hour endurance, RF conditions, or Matrix relay behavior. The run
# is bounded on purpose; widen the bounds only for an explicit campaign.
#
# REQUIREMENT FOR THE RIG
# -----------------------
# Same as websocket-roundtrip.
# =============================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

SCENARIO="websocket-soak"

require_ws_rig
ws_require_surface

SC_LOG "[${SCENARIO}] bounded soak over wss://: rounds=${WS_SOAK_ROUNDS} interval=${WS_SOAK_INTERVAL}s evict-every=${WS_SOAK_EVERY} deadline=${WS_SOAK_DEADLINE}s"
capture SOAK ws_run soak "${WS_FRONT_HOST}" "${WS_FRONT_PORT}" \
	--peer-host "${WS_PEER_HOST}" --peer-port "${WS_PEER_PORT}" \
	--rounds "${WS_SOAK_ROUNDS}" --interval "${WS_SOAK_INTERVAL}" \
	--evict-every "${WS_SOAK_EVERY}" --deadline "${WS_SOAK_DEADLINE}" \
	--tls --ca /certs/ca.pem --server-name "${WS_SERVER_NAME}"
if ((SC_STATUS != 0)); then
	SC_FAIL "the bounded WebSocket soak failed" "${SOAK}"
fi

ROUNDS_OK="$(ws_json_get "${SOAK}" rounds_ok)"
ROUNDS_REQ="$(ws_json_get "${SOAK}" rounds_requested)"
EVICTIONS="$(ws_json_get "${SOAK}" evictions)"
RECONNECTS="$(ws_json_get "${SOAK}" reconnects)"
LATENCY="$(ws_json_get "${SOAK}" max_roundtrip_latency)"
[[ ${ROUNDS_OK} == "${ROUNDS_REQ}" ]] ||
	SC_FAIL "the soak finished ${ROUNDS_OK}/${ROUNDS_REQ} rounds" "${SOAK}"
((EVICTIONS >= 1)) ||
	SC_FAIL "the soak staged no eviction" "${SOAK}"
((RECONNECTS >= 1)) ||
	SC_FAIL "the soak exercised no reconnect" "${SOAK}"

SC_PASS "bounded WebSocket soak: keepalive endurance + staged 4001 evictions with reconnects" \
	"endpoint: $(ws_json_get "${SOAK}" endpoint)" \
	"rounds ok: ${ROUNDS_OK}/${ROUNDS_REQ}" \
	"staged evictions: ${EVICTIONS}, explicit reconnects: ${RECONNECTS}" \
	"max round-trip latency: ${LATENCY}s" \
	"verdict: $(ws_json_get "${SOAK}" verdict)"
