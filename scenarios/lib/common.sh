# =============================================================================
# Shared bash helpers for scenario scripts. Sourced by every scenario-*.sh.
# Provides config loading, lab-tools execution wrappers, assertion helpers
# with printed evidence, and bounded polling.
#
# Contract: a scenario script exits 0 = PASS, 2 = SKIP (neutral), anything
# else = FAIL. Every assertion prints the evidence it checked.
# =============================================================================
# shellcheck shell=bash
# SC_EVIDENCE accepts either stdin or optional arguments.
# shellcheck disable=SC2119,SC2120

SCENARIO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAB_ROOT="$(cd "${SCENARIO_DIR}/.." && pwd)"
LIB_DIR="${SCENARIO_DIR}/lib"

# --- Config -----------------------------------------------------------------
# 1) scenarios/config.env (contract defaults), 2) environment, 3) the rig's
# lab/state/scenario.env overrides (sourced last). No config file is written.
_lab_source_config() {
	local file
	for file in "${SCENARIO_DIR}/config.env" "${LAB_ROOT}/lab/state/scenario.env"; do
		if [[ -f ${file} ]]; then
			# shellcheck disable=SC1090
			source "${file}"
		fi
	done
}
_lab_source_config

LAB_COMPOSE_FILE="${LAB_COMPOSE_FILE:-${LAB_ROOT}/compose.yaml}"
SCENARIOS_LIB_DIR="${SCENARIOS_LIB_DIR:-/scenarios/lib}"
export SYNAPSE_URL LAB_SERVER_NAME LAB_RUNTIME_JSON \
	BOT_A_MXID BOT_B_MXID BOT_C_MXID UNTRUSTED_LOCALPART DRIVER_LOCALPART \
	HUMAN_ALICE_LOCALPART HUMAN_BOB_LOCALPART \
	MESHNET_A MESHNET_B MAP_DB_A MAP_DB_B MAP_DB_C \
	PLUGIN_OBS_A PLUGIN_OBS_B PLUGIN_OBS_C \
	NODE_A_HOST NODE_A_PORT NODE_A_PEER_HOST NODE_A_PEER_PORT \
	NODE_B_HOST NODE_B_PORT NODE_B_PEER_HOST NODE_B_PEER_PORT \
	NODE_C_HOST NODE_C_PORT \
	MATRIX_WAIT_SECONDS RADIO_WAIT_SECONDS SNIFF_WAIT_SECONDS \
	ROOM_ALPHA_CH0_ALIAS ROOM_ALPHA_CH2_ALIAS \
	ROOM_BETA_CH0_ALIAS ROOM_BETA_CH2_ALIAS ROOM_OTHER_ALIAS
# Human tokens may be published by the rig under either naming.
export LAB_TOKEN_ALICE LAB_TOKEN_BOB

# --- Logging / verdicts -------------------------------------------------------
SC_TS() { date +%s%3N; }
SC_LOG() { echo "[scenario] $*"; }
SC_EVIDENCE() { # indented evidence block from stdin or args
	if [[ $# -gt 0 ]]; then
		echo "            $*"
	else
		sed 's/^/            /'
	fi
}

SC_PASS() {
	echo "PASS: $1"
	if [[ $# -gt 1 ]]; then
		shift
		printf '%s\n' "$*" | SC_EVIDENCE
	fi
}

SC_FAIL() {
	local __reason="$1"
	echo "FAIL: ${__reason}" >&2
	if [[ $# -gt 1 ]]; then
		shift
		printf '%s\n' "$*" | SC_EVIDENCE >&2
	fi
	# When a case-family harness (sc_family_case) drives this verdict, hand
	# the reason to the parent so the per-case record carries it. The file
	# is a harness implementation detail; unset outside a family case.
	if [[ -n ${SC_CASE_REASON_FILE:-} ]]; then
		printf 'FAIL: %s\n' "${__reason}" >>"${SC_CASE_REASON_FILE}" 2>/dev/null || true
	fi
	exit 1
}

SC_SKIP() {
	local __reason="$1"
	echo "SKIP: ${__reason}"
	[[ $# -gt 1 ]] && printf '%s\n' "$2" | SC_EVIDENCE
	if [[ -n ${SC_CASE_REASON_FILE:-} ]]; then
		printf 'SKIP: %s\n' "${__reason}" >>"${SC_CASE_REASON_FILE}" 2>/dev/null || true
	fi
	exit 2
}

# --- Case-family harness -------------------------------------------------------
# A family scenario runs several independent cases; a case that fails or cannot
# start must not forfeit its siblings (2026-12-20: medre-reactions' beta case
# never executed automatically because alpha failed first, and an optional-room
# guard converted a whole family into one SKIP).
#
# sc_family_case runs the case body in a SUBSHELL with errexit explicitly
# re-armed, so the body's SC_FAIL/SC_SKIP exit (or any bare failing command,
# exactly as under the script's own set -e) is contained to that case while its
# EXIT traps - sniffer/collector teardown - still fire for it. Every case gets
# one row; sc_family_finish prints a per-case tally when any case did not pass
# and decides the family verdict:
#   any FAIL     -> exit 1
#   else NOT RUN -> exit 2 (neutral, the optional-capability SKIP contract)
#   else         -> exit 0 with NO additional output: a fully passing family
#                   reports exactly as before.
SC_FAMILY_NAMES=()
SC_FAMILY_STATUS=()
SC_FAMILY_REASONS=()

sc_family_case() {
	# sc_family_case NAME -- CASE_BODY [args...]
	local name="$1"
	shift
	[[ ${1:-} == "--" ]] && shift
	local reason_file rc status reason=""
	# The reason hand-off files live beside the scenario logs; a standalone
	# scenario run must not depend on lab/run-scenarios.sh having made the
	# directory first.
	mkdir -p "${LAB_ROOT}/lab/logs/scenarios"
	reason_file="$(mktemp "${LAB_ROOT}/lab/logs/scenarios/case-reason-XXXXXX")"
	SC_CASE_REASON_FILE="${reason_file}"
	export SC_CASE_REASON_FILE
	set +e
	(
		set -o errexit
		"$@"
	)
	rc=$?
	set -e
	unset SC_CASE_REASON_FILE
	case "${rc}" in
	0) status="PASS" ;;
	2) status="NOT RUN" ;;
	*) status="FAIL" ;;
	esac
	[[ -f ${reason_file} ]] && reason="$(tail -n 1 "${reason_file}")"
	rm -f "${reason_file}"
	if ((rc != 0)); then
		# A body that aborted without reaching SC_FAIL/SC_SKIP (a bare failing
		# command under errexit, or a raw exit) still gets an honest reason.
		[[ -z ${reason} ]] && reason="case exited ${rc} without a recorded verdict reason"
		SC_LOG "case ${name}: ${status}${reason:+ - ${reason}}"
	fi
	SC_FAMILY_NAMES+=("${name}")
	SC_FAMILY_STATUS+=("${status}")
	SC_FAMILY_REASONS+=("${reason}")
}

sc_family_case_not_run() {
	# sc_family_case_not_run NAME REASON [EVIDENCE]
	# Record a case that cannot start (e.g. its optional rig room was not
	# resolved) WITHOUT running it, so its reason is on the record and its
	# siblings still run.
	local name="$1" reason="$2"
	echo "SKIP: ${reason}"
	[[ $# -gt 2 ]] && printf '%s\n' "${3}" | SC_EVIDENCE
	SC_LOG "case ${name}: NOT RUN - ${reason}"
	SC_FAMILY_NAMES+=("${name}")
	SC_FAMILY_STATUS+=("NOT RUN")
	SC_FAMILY_REASONS+=("${reason}")
}

sc_family_finish() {
	local index failed=0 notrun=0
	for index in "${!SC_FAMILY_NAMES[@]}"; do
		case "${SC_FAMILY_STATUS[${index}]}" in
		FAIL) failed=$((failed + 1)) ;;
		"NOT RUN") notrun=$((notrun + 1)) ;;
		esac
	done
	if ((failed > 0 || notrun > 0)); then
		echo ""
		echo "--- case results ---"
		for index in "${!SC_FAMILY_NAMES[@]}"; do
			printf ' %-8s %-24s %s\n' \
				"${SC_FAMILY_STATUS[${index}]}" \
				"${SC_FAMILY_NAMES[${index}]}" \
				"${SC_FAMILY_REASONS[${index}]}"
		done
	fi
	if ((failed > 0)); then
		exit 1
	fi
	if ((notrun > 0)); then
		exit 2
	fi
}

# --- lab-tools execution ------------------------------------------------------
# Runs a command inside lab-tools; $@ after '--' is the argv.
compose() {
	docker compose -f "${LAB_COMPOSE_FILE}" ${LAB_COMPOSE_PROFILES:+${LAB_COMPOSE_PROFILES}} "$@"
}

# docker compose exec does NOT inherit host env, so the scenario contract is
# passed explicitly with -e flags on every exec. Helpers treat empty values
# as unset, so rig-published overrides (lab/state/scenario.env) and contract
# defaults both flow through.
SCENARIO_ENV_VARS=(
	SYNAPSE_URL LAB_SERVER_NAME LAB_RUNTIME_JSON
	BOT_A_MXID BOT_B_MXID BOT_C_MXID UNTRUSTED_LOCALPART DRIVER_LOCALPART
	HUMAN_ALICE_LOCALPART HUMAN_BOB_LOCALPART LAB_TOKEN_ALICE LAB_TOKEN_BOB
	MESHNET_A MESHNET_B
	MAP_DB_A MAP_DB_B MAP_DB_C
	PLUGIN_OBS_A PLUGIN_OBS_B PLUGIN_OBS_C
	NODE_A_HOST NODE_A_PORT NODE_A_PEER_HOST NODE_A_PEER_PORT
	NODE_B_HOST NODE_B_PORT NODE_B_PEER_HOST NODE_B_PEER_PORT
	NODE_C_HOST NODE_C_PORT
	MATRIX_WAIT_SECONDS RADIO_WAIT_SECONDS SNIFF_WAIT_SECONDS
)
SCENARIO_ENV_ARGS=()
for _sc_var in "${SCENARIO_ENV_VARS[@]}"; do
	SCENARIO_ENV_ARGS+=(-e "${_sc_var}=${!_sc_var:-}")
done
unset _sc_var

tools_exec() {
	compose exec -T "${SCENARIO_ENV_ARGS[@]}" lab-tools "$@"
}

# Run one of the scenario helper python scripts inside lab-tools.
# Usage: lib_py <script-name.py> [args...]
lib_py() {
	local script="$1"
	shift
	tools_exec python3 "${SCENARIOS_LIB_DIR}/${script}" "$@"
}

# --- WebSocket profile helpers (scenario-websocket-*.sh) -----------------------
# The `websocket` profile is OPT-IN and its qualification client runs in the
# ONE-SHOT ws-probe container (the lab-tools image with mtjk), never in the
# standing lab-tools: lab-tools' networks do not include the private mesh-ws
# network, and the node's single WebSocket slot must never see a stray
# client. `ws_run` starts no standing container (`compose run --rm`).
#
# require_ws_rig SKIPs unless the profile is up and the certificate material
# exists (lab/websocket/gen-certs.sh writes it into the gitignored
# lab/state/websocket/ tree, which compose binds read-only into ws-probe at
# /certs).
ws_run() {
	local -a command=(python3 "${SCENARIOS_LIB_DIR}/ws_client.py")
	if [[ $1 == soak ]]; then
		# Bound the probe inside the container, including blocking SDK calls.
		command=(timeout --kill-after=2s "${WS_SOAK_DEADLINE}s" "${command[@]}")
	fi
	docker compose -f "${LAB_COMPOSE_FILE}" --profile websocket \
		run --rm --no-deps ws-probe "${command[@]}" "$@"
}

require_ws_rig() {
	local running
	running="$(docker compose -f "${LAB_COMPOSE_FILE}" --profile websocket ps --status running --services 2>/dev/null || true)"
	if ! grep -Fxq meshtasticd-ws <<<"${running}"; then
		SC_SKIP "websocket profile not running (meshtasticd-ws is down)" \
			"REQUIREMENT FOR THE RIG: compose profile 'websocket' up (lab/up.sh --websocket); these scenarios are opt-in and are not part of ALL_SCENARIOS"
	fi
	if ! grep -Fxq ws-tls-front <<<"${running}"; then
		SC_SKIP "websocket profile not running (ws-tls-front is down)" \
			"REQUIREMENT FOR THE RIG: compose profile 'websocket' up (lab/up.sh --websocket)"
	fi
	if [[ ! -f ${LAB_ROOT}/${WS_CA_FILE} ]]; then
		SC_SKIP "no WebSocket certificate material at ${WS_CA_FILE}" \
			"REQUIREMENT FOR THE RIG: run lab/websocket/gen-certs.sh, then bring the profile up (lab/up.sh --websocket)"
	fi
}

# ws_json_get JSON KEY: one field of a ws_client.py verdict, parsed on the
# host (the verdict JSON arrives as argv, so no container round trip).
# `docker compose run` prints container progress lines around the verdict,
# so the parse reads the LAST line that is a JSON object.
ws_json_get() {
	python3 -c "
import json, sys
payload = {}
for line in reversed(sys.argv[1].splitlines()):
    line = line.strip()
    if line.startswith('{'):
        payload = json.loads(line)
        break
value = payload
for segment in sys.argv[2].split('.'):
    if isinstance(value, list):
        value = value[int(segment)]
    elif isinstance(value, dict):
        value = value.get(segment)
    else:
        value = None
        break
if value is None:
    print('null')
elif isinstance(value, str):
    print(value, end='')
else:
    print(json.dumps(value, ensure_ascii=False))
" "$1" "$2"
}

# ws_require_surface: shared gates for every websocket scenario. SKIPs name
# the missing rig capability precisely:
#   * route "absent"  the firmware build predates the WebSocket PhoneAPI
#     (meshtastic/firmware PR #12413); bring up a firmware build containing it.
#   * route "silent"  the plain PhoneAPI listener behind the TLS front is
#     absent (the same firmware requirement, from the build in use).
#   * transport exit 2  the running lab-tools image has no WebSocket
#     transport; the hint names the image rebuild the post15 pin requires.
#     ws_client.py probes run stdlib-only, so this gate
#     follows the route gate and the operator sees both facts.
ws_require_surface() {
	local probe_json transport_json
	capture probe_json ws_run probe "${WS_FRONT_HOST}" "${WS_FRONT_PORT}" \
		--tls --ca /certs/ca.pem --server-name "${WS_SERVER_NAME}"
	if ((SC_STATUS != 0)); then
		case "$(ws_json_get "${probe_json}" route)" in
		absent)
			SC_SKIP "the node's firmware has no PhoneAPI WebSocket route" \
				"${probe_json}
REQUIREMENT FOR THE RIG: a meshtasticd build containing the WebSocket PhoneAPI (meshtastic/firmware PR #12413, merged 2026-11-24); the firmware build in use predates it"
			;;
		silent)
			SC_SKIP "no plain PhoneAPI listener behind the TLS front" \
				"${probe_json}
REQUIREMENT FOR THE RIG: the same firmware requirement as the route (Webserver.HTTPPort ships with the WebSocket PhoneAPI)"
			;;
		*)
			SC_FAIL "the WebSocket front did not answer the route probe" \
				"${probe_json}"
			;;
		esac
	fi
	capture transport_json ws_run check-transport
	if ((SC_STATUS == 2)); then
		SC_SKIP "the installed mtjk has no WebSocket transport" \
			"${transport_json}"
	fi
	((SC_STATUS == 0)) ||
		SC_FAIL "the WebSocket transport check failed" "${transport_json}"
}

# Preflight: rig must be up and scenarios mounted into lab-tools.
require_rig() {
	if ! docker compose -f "${LAB_COMPOSE_FILE}" ps --status running --services 2>/dev/null | grep -Fxq lab-tools; then
		SC_SKIP "rig not running (lab-tools container is down)" \
			"start the rig with lab/up.sh, then rerun; scenarios never manage containers"
	fi
	if ! tools_exec test -d "${SCENARIOS_LIB_DIR}" >/dev/null 2>&1; then
		SC_SKIP "scenarios/lib is not mounted into lab-tools at ${SCENARIOS_LIB_DIR}" \
			"REQUIREMENT FOR THE RIG: bind-mount ./scenarios into lab-tools (see scenarios/README.md)"
	fi
}

# --- Markers / uid ------------------------------------------------------------
SC_UID() { printf '%s-%s-%s' "$(date +%s)" "$$" "${RANDOM}"; }

# --- Room resolution ------------------------------------------------------------
# Sets ROOM_ALPHA_CH0_ID / ROOM_ALPHA_CH2_ID / ROOM_BETA_CH0_ID /
# ROOM_BETA_CH2_ID / ROOM_OTHER_ID from the rig's runtime.json (alias
# fallbacks from config.env). resolve.py tolerates unresolvable optional
# rooms (empty value).
resolve_rooms() {
	# Alias env values may be "#localpart", "localpart", or "localpart:homeserver";
	# resolve.py looks runtime.json up by BARE localpart and echoes it as the key.
	local _al
	local alias_localparts=()
	for _al in \
		"${ROOM_ALPHA_CH0_ALIAS:-}" \
		"${ROOM_ALPHA_CH2_ALIAS:-}" \
		"${ROOM_BETA_CH0_ALIAS:-}" \
		"${ROOM_BETA_CH2_ALIAS:-}" \
		"${ROOM_BRIDGE_CH0_ALIAS:-}" \
		"${ROOM_BRIDGE_CH2_ALIAS:-}" \
		"${ROOM_OTHER_ALIAS:-}"; do
		[[ -n ${_al} ]] || continue
		_al="${_al#\#}"
		alias_localparts+=("${_al%%:*}")
	done
	unset _al
	local resolved
	if ! resolved=$(lib_py resolve.py "${alias_localparts[@]}" 2>&1); then
		SC_SKIP "cannot resolve rooms from runtime.json" "${resolved}"
	fi
	ROOM_ALPHA_CH0_ID=""
	ROOM_ALPHA_CH2_ID=""
	ROOM_BETA_CH0_ID=""
	ROOM_BETA_CH2_ID=""
	ROOM_BRIDGE_CH0_ID=""
	ROOM_BRIDGE_CH2_ID=""
	ROOM_OTHER_ID=""
	# Alias env values may be "#localpart", "localpart", or "localpart:homeserver";
	# resolve.py always reports bare localparts. Normalize to the bare localpart.
	local key_a0="${ROOM_ALPHA_CH0_ALIAS#\#}" key_a2="${ROOM_ALPHA_CH2_ALIAS#\#}"
	local key_b0="${ROOM_BETA_CH0_ALIAS#\#}" key_b2="${ROOM_BETA_CH2_ALIAS#\#}"
	local key_ot="${ROOM_OTHER_ALIAS#\#}"
	local key_br0="${ROOM_BRIDGE_CH0_ALIAS#\#}" key_br2="${ROOM_BRIDGE_CH2_ALIAS#\#}"
	key_a0="${key_a0%%:*}" key_a2="${key_a2%%:*}" key_b0="${key_b0%%:*}"
	key_b2="${key_b2%%:*}" key_ot="${key_ot%%:*}"
	key_br0="${key_br0%%:*}" key_br2="${key_br2%%:*}"
	local line
	while IFS= read -r line; do
		case "${line}" in
		"${key_a0}"=*) ROOM_ALPHA_CH0_ID="${line#*=}" ;;
		"${key_a2}"=*) ROOM_ALPHA_CH2_ID="${line#*=}" ;;
		"${key_b0}"=*) ROOM_BETA_CH0_ID="${line#*=}" ;;
		"${key_b2}"=*) ROOM_BETA_CH2_ID="${line#*=}" ;;
		"${key_br0}"=*) ROOM_BRIDGE_CH0_ID="${line#*=}" ;;
		"${key_br2}"=*) ROOM_BRIDGE_CH2_ID="${line#*=}" ;;
		"${key_ot}"=*) ROOM_OTHER_ID="${line#*=}" ;;
		esac
	done <<<"${resolved}"
	[[ -n ${ROOM_ALPHA_CH0_ID} && -n ${ROOM_BETA_CH0_ID} ]] ||
		SC_SKIP "per-meshnet rooms unresolved (provision the rig first: lab/tools/provision.py)"
}

# --- Peer sniffing ----------------------------------------------------------------
# A node serves ONE api client at a time: a new client force-closes the
# standing one, and the meshtastic transport auto-reconnects (up to 8
# attempts), so a leaked listener will keep evicting whoever holds the
# slot. Sniffers therefore attach ONLY to peer nodes, never run alongside
# an injection on the same node, stop any previous generation on arm, and
# are killed inside lab-tools by tag on stop (a host-side kill of the
# docker-exec client leaves the container-side process alive).
#
# start_sniffer OUT_VAR HOST PORT [--timeout S] [--expect-text X] [--expect-reply-id P]
#   Starts radio.py listen in the background (stdout+stderr to a host temp
#   file), sets ${OUT_VAR} to that file and ${OUT_VAR}_PID to the job pid,
#   and blocks (bounded) until the listener reports readiness.
# stop_sniffer PID TMPFILE
#   Kills the sniffer job AND its container-side listener, then removes the
#   temp file.
start_sniffer() {
	local out="$1"
	shift
	local tmp pid old_pid_var old_pid
	old_pid_var="${out}_PID"
	old_pid="${!old_pid_var:-}"
	if [[ -n ${old_pid} ]]; then
		stop_sniffer "${old_pid}" "${!out:-}"
	fi
	tmp="$(mktemp "${LAB_ROOT}/lab/logs/scenarios/sniff-XXXXXX.log")"
	# shellcheck disable=SC2094 # Child-language syntax or named output, not a host-shell read.
	lib_py radio.py listen "$@" --tag "$(basename "${tmp}" .log)" >"${tmp}" 2>&1 &
	pid=$!
	printf -v "${out}" '%s' "${tmp}"
	printf -v "${out}_PID" '%s' "${pid}"
	# Block until the listener prints its readiness marker (bounded): a
	# relay send right after arming can otherwise slip through the
	# TCP-connect + waitForConfig subscribe window and be missed silently.
	local deadline=$((SECONDS + 20))
	while ((SECONDS < deadline)); do
		grep -q '"listening"' "${tmp}" && return 0
		kill -0 "${pid}" 2>/dev/null || break
		sleep 0.5
	done
}

stop_sniffer_kill_by_tag() { # TAG - kill container-side radio.py listeners
	tools_exec python3 -c '
import os, signal, sys
tag = sys.argv[1]
for entry in os.listdir("/proc"):
    if not entry.isdigit():
        continue
    try:
        with open(f"/proc/{entry}/cmdline", "rb") as fh:
            cmdline = fh.read().decode("utf-8", "replace")
    except OSError:
        continue
    if "radio.py" in cmdline and tag in cmdline:
        try:
            os.kill(int(entry), signal.SIGKILL)
        except OSError:
            pass
' "$1" >/dev/null 2>&1 || true
}

stop_sniffer() {
	local pid="$1" tmp="$2"
	[[ -n ${pid} ]] && kill "${pid}" >/dev/null 2>&1 || true
	wait "${pid}" 2>/dev/null || true
	if [[ -n ${tmp} && -e ${tmp} ]]; then
		stop_sniffer_kill_by_tag "$(basename "${tmp}" .log)"
	fi
	rm -f "${tmp}"
}

# --- Bounded wait ---------------------------------------------------------------
# wait_until <timeout-seconds> <command...>: retries the command until it
# exits 0; prints the command's last output on timeout (nonzero exit).
wait_until() {
	local timeout="$1"
	shift
	local deadline=$((SECONDS + timeout))
	local output=""
	while ((SECONDS < deadline)); do
		if output=$("$@" 2>&1); then
			return 0
		fi
		sleep 2
	done
	printf '%s\n' "${output}" >&2
	return 1
}

# Capture a value from a command into a variable without dying under set -e.
# capture VAR command...   (sets VAR and SC_STATUS)
capture() {
	local __var="$1"
	shift
	local __out
	if __out=$("$@" 2>&1); then
		printf -v "${__var}" '%s' "${__out}"
		SC_STATUS=0
	else
		printf -v "${__var}" '%s' "${__out}"
		SC_STATUS=1
	fi
}

# --- JSON field extraction (jq is installed in lab-tools) ----------------------
# jq_get JSON EXPR
jq_get() {
	tools_exec python3 -c "
import json, sys
payload = json.loads(sys.argv[1])
current = payload
for segment in sys.argv[2].split('.'):
    if not segment:
        continue
    if isinstance(current, list):
        current = current[int(segment)]
        continue
    if not isinstance(current, dict) or segment not in current:
        current = None
        break
    current = current[segment]
print('null' if current is None else json.dumps(current, ensure_ascii=False))
" "$1" "$2"
}
