#!/usr/bin/env bash
# =============================================================================
# Scenario: websocket-roundtrip
#
# OPT-IN scenario for the WebSocket qualification profile (compose profile
# `websocket`). It is deliberately NOT part of ALL_SCENARIOS: the default
# scenario suite must stay free of the websocket rig, and this case SKIPs
# (exit 2) whenever the profile, the transport pin or the firmware route is
# absent (each SKIP names which).
#
# WHAT IT PROVES
# --------------
# Round-trip delivery through the Meshtastic WebSocket PhoneAPI transport
# (mtjk WebSocketInterface), in BOTH directions and over BOTH surfaces:
#   * outbound: text SENT over the WebSocket session (wss:// through the
#     lab-CA TLS front, then ws:// direct to the node's plain listener)
#     crosses the sim radio and is sniffed on the PEER node's fromRadio
#     stream;
#   * inbound: text injected from the PEER node arrives on the SAME
#     WebSocket session.
# The wss:// leg verifies the front's certificate chain against the lab CA
# (mtjk honors the supplied context only for wss:// and verifies by
# default), so CA verification is exercised as part of delivery, not
# asserted separately.
#
# WHAT IT DOES NOT PROVE
# ----------------------
# Slot eviction or endurance (websocket-4001-reconnect and
# websocket-soak cover those). Matrix relay behavior: nothing here
# bridges to a relay; the ws node is dedicated to this profile.
#
# SINGLE-CLIENT RULE
# ------------------
# The radio's WebSocket endpoint serves ONE client (close 4001 on
# replacement). Only this scenario's client attaches to the ws node, and
# the peer node carries only the sniff/inject client.
#
# REQUIREMENT FOR THE RIG
# -----------------------
# compose profile `websocket` up (lab/up.sh --websocket), certificate
# material generated (lab/websocket/gen-certs.sh), an mtjk with the
# WebSocket transport (lab/tools/Dockerfile pin), and firmware with the
# PhoneAPI WebSocket route.
# =============================================================================
set -euo pipefail
# shellcheck source=lib/common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

SCENARIO="websocket-roundtrip"

require_ws_rig
ws_require_surface

# --- wss:// leg: CA-verified through the TLS front ----------------------------
MARKER_WSS="WSRT-WSS-$(SC_UID)"
SC_LOG "[${SCENARIO}] wss:// round trip through the TLS front: ${MARKER_WSS}"
capture ROUND_WSS ws_run roundtrip "${WS_FRONT_HOST}" "${WS_FRONT_PORT}" \
	--peer-host "${WS_PEER_HOST}" --peer-port "${WS_PEER_PORT}" \
	--marker "${MARKER_WSS}" \
	--tls --ca /certs/ca.pem --server-name "${WS_SERVER_NAME}" \
	--phase-timeout "${RADIO_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	SC_FAIL "wss:// round trip through the TLS front failed" "${ROUND_WSS}"
fi
SC_PASS "wss:// round trip (CA-verified TLS front): send -> peer sniff, peer inject -> session receive" \
	"${ROUND_WSS}"

# --- ws:// leg: direct to the node's plain PhoneAPI listener -------------------
MARKER_WS="WSRT-WS-$(SC_UID)"
SC_LOG "[${SCENARIO}] ws:// round trip direct to the node: ${MARKER_WS}"
capture ROUND_WS ws_run roundtrip "${WS_NODE_HOST}" "${WS_NODE_PLAIN_PORT}" \
	--peer-host "${WS_PEER_HOST}" --peer-port "${WS_PEER_PORT}" \
	--marker "${MARKER_WS}" \
	--phase-timeout "${RADIO_WAIT_SECONDS}"
if ((SC_STATUS != 0)); then
	SC_FAIL "ws:// round trip direct to the node failed" "${ROUND_WS}"
fi
SC_PASS "ws:// round trip (plain listener): send -> peer sniff, peer inject -> session receive" \
	"${ROUND_WS}"

SC_PASS "round-trip delivery through the WebSocket transport on both surfaces" \
	"wss endpoint: $(ws_json_get "${ROUND_WSS}" endpoint)" \
	"wss send packet id: $(ws_json_get "${ROUND_WSS}" ws_send_packet_id), peer sniff packet id: $(ws_json_get "${ROUND_WSS}" peer_sniff.packet_id)" \
	"wss inbound packet id: $(ws_json_get "${ROUND_WSS}" ws_receive.packet_id)" \
	"ws endpoint: $(ws_json_get "${ROUND_WS}" endpoint)" \
	"ws send packet id: $(ws_json_get "${ROUND_WS}" ws_send_packet_id), peer sniff packet id: $(ws_json_get "${ROUND_WS}" peer_sniff.packet_id)" \
	"ws inbound packet id: $(ws_json_get "${ROUND_WS}" ws_receive.packet_id)"
