# =============================================================================
# Shared helpers for the adapter-at-head fake-leg scenarios
# (scenario-telegram-*.sh, scenario-discord-*.sh). Sourced AFTER lib/common.sh.
#
# The fake legs qualify the REAL adapters at their held heads
# (sources.lock.json medre-adapter-telegram / medre-adapter-discord) against
# the BASE-rig fakes:
#   * telegram-fake serves the six Bot API methods the adapter uses; its
#     control plane (same port) scripts faults/updates and serves the
#     recorded wire log at GET /__control/log (entries carry seq, method,
#     payload, status, responded);
#   * discord-fake serves hikari-shaped REST + gateway; its control plane
#     (port 18082) scripts faults/ingress and serves GET /control/log
#     (kinds: rest / dispatch / gateway) and GET /control/state.
# Both fakes publish loopback-only on the HOST (the lab's untrusted-input
# rule), so every assertion reads the recorded log with host-side python3 —
# the lab-tools container shares no network with the fakes. The adapter
# itself runs in a ONE-SHOT probe container (never a rig service; the runner
# never manages containers, and `docker run --rm` starts no rig state) on the
# compose-pinned fake network:
#   * telegram: aiogram pointed at http://telegram-fake:18080 through the
#     instance contract's recorded launch-time library wiring
#     (TelegramAPIServer.from_base — the harness-proven pairing; the adapter
#     byte-stream is unchanged);
#   * discord: the UNPATCHED adapter — REST reaches the fake through the
#     lab-only redirect (extra_hosts discord.com -> the TLS front, lab CA in
#     the system trust store: exactly the two wiring lines
#     lab/config/medre-adapter-discord.yaml records), the gateway dials the
#     fake's advertised ws://discord-fake:18081.
#
# LEG ABSENCE IS A FAILURE, NOT A SKIP: the fakes are part of every base
# bring-up (lab/up.sh builds and starts them unconditionally), so a missing
# leg is a mis-delivered rig and the scenario fails loudly instead of
# skipping silently. The runner's SKIP contract is for OPTIONAL rig
# features; these legs are not optional.
# =============================================================================
# shellcheck shell=bash

export TELEGRAM_FAKE_SERVICE TELEGRAM_FAKE_URL TELEGRAM_FAKE_TOKEN \
	TELEGRAM_FAKE_CHAT TELEGRAM_FAKE_TOPIC TELEGRAM_FAKE_ADDRESS \
	DISCORD_FAKE_SERVICE DISCORD_FAKE_CONTROL_URL DISCORD_FAKE_TOKEN \
	DISCORD_FAKE_CHANNEL DISCORD_FAKE_HUMAN_AUTHOR DISCORD_FAKE_HUMAN_AUTHOR_2 \
	DISCORD_FAKE_NETWORK DISCORD_FRONT_IP DISCORD_CA_FILE \
	FAKE_PROBE_IMAGE FAKE_LEG_VENVS FAKE_WAIT_SECONDS

# --- Control-plane IO (host-side; the fakes publish loopback) -----------------
# fake_get BASE PATH | fake_get FULL-URL: one GET, body on stdout, nonzero on
# any error. The leg guard passes the pre-joined state URL as one argument.
fake_get() {
	local url
	if (($# >= 2)); then
		url="$1$2"
	else
		url="$1"
	fi
	python3 - "$url" <<'PYFAKEGET'
import sys, urllib.request

with urllib.request.urlopen(sys.argv[1], timeout=10) as response:
    print(response.read().decode())
PYFAKEGET
}

# fake_post BASE PATH JSON: one POST, body on stdout, nonzero on HTTP errors.
fake_post() {
	python3 - "$1" "$2" "$3" <<'PYFAKEPOST'
import sys, urllib.error, urllib.request

request = urllib.request.Request(
    sys.argv[1] + sys.argv[2],
    data=sys.argv[3].encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
try:
    with urllib.request.urlopen(request, timeout=10) as response:
        print(response.read().decode())
except urllib.error.HTTPError as error:
    print(f"HTTP {error.code}: {error.read().decode()}", file=sys.stderr)
    sys.exit(1)
PYFAKEPOST
}

# fake_log_json BASE PATH: one control-log read printed as-is (JSON).
fake_log_json() {
	fake_get "$1" "$2"
}

# --- Leg guard (loud) ---------------------------------------------------------
# require_fake_leg SERVICE STATE_URL
#   The compose service must be running and its control plane must answer its
#   state probe. Any absence is a FAIL with the exact bring-up requirement.
require_fake_leg() {
	local service="$1" state_url="$2" running state
	running="$(compose ps --status running --services 2>/dev/null || true)"
	if ! grep -Fxq "${service}" <<<"${running}"; then
		SC_FAIL "fake leg absent: ${service} is not running" \
			"running services: $(echo "${running}" | tr '\n' ' ')" $'\n'"REQUIREMENT FOR THE RIG: the fakes come up with every base bring-up — lab/up.sh builds and starts telegram-fake, discord-fake and discord-tls-front (cert material first); bring the rig up and rerun"
	fi
	if ! state="$(fake_get "${state_url}")"; then
		SC_FAIL "fake leg ${service} is running but its control plane did not answer ${state_url}" \
			"${state}" $'\n'"REQUIREMENT FOR THE RIG: the fakes publish loopback-only on the host (compose.yaml); the control plane must answer the state probe before any scenario can script or read this leg"
	fi
	SC_LOG "fake leg verified: ${service} up, control plane answered (${state})"
}

# --- Pinned-checkout resolution -----------------------------------------------
# athead_source_path SOURCE-NAME: environment > LAB_ROOT/.env > sources/<name>.
athead_source_path() {
	local name="$1" var value
	case "${name}" in
	medre) var="MEDRE_SRC" ;;
	medre-adapter-telegram) var="MEDRE_TELEGRAM_SRC" ;;
	medre-adapter-discord) var="MEDRE_DISCORD_SRC" ;;
	*) return 1 ;;
	esac
	value="${!var:-}"
	if [[ -z ${value} && -f ${LAB_ROOT}/.env ]]; then
		value="$(sed -n "s/^${var}=//p" "${LAB_ROOT}/.env" | tail -1 | tr -d "'\"")"
	fi
	if [[ -z ${value} ]]; then
		value="${LAB_ROOT}/sources/${name}"
	fi
	printf '%s' "${value}"
}

# athead_require_checkouts ADAPTER-NAME
#   Resolves the medre-core and adapter checkouts, then verifies each sits at
#   the sources.lock.json ref (prepare reconciles them; drift would qualify
#   bytes nobody pinned). Exports ATHEAD_MEDRE_SRC / ATHEAD_ADAPTER_SRC.
#   Checkout absence/drift is a FAIL naming the exact prepare command.
athead_require_checkouts() {
	local adapter="$1" lock_refs path head
	lock_refs="$(python3 - "${LAB_ROOT}" "${adapter}" <<'PYATHEADREFS'
import json, sys
from pathlib import Path

root = Path(sys.argv[1])
lock = json.loads((root / "sources.lock.json").read_text(encoding="utf-8"))
print(lock["medre"]["ref"], lock[sys.argv[2]]["ref"])
PYATHEADREFS
	)" || SC_FAIL "cannot read the qualified pins from ${LAB_ROOT}/sources.lock.json" \
		"${lock_refs}"
	local medre_ref adapter_ref
	read -r medre_ref adapter_ref <<<"${lock_refs}"
	ATHEAD_MEDRE_REF="${medre_ref}"
	ATHEAD_ADAPTER_REF="${adapter_ref}"
	path="$(athead_source_path medre)"
	if [[ ! -d ${path} ]]; then
		SC_FAIL "the pinned medre core checkout is missing (${path})" \
			"REQUIREMENT FOR THE RIG: python3 -m medre_lab docker prepare clones every pinned checkout and records the paths in ${LAB_ROOT}/.env"
	fi
	ATHEAD_MEDRE_SRC="${path}"
	head="$(git -C "${path}" rev-parse HEAD 2>/dev/null)" ||
		SC_FAIL "cannot read the HEAD of the medre core checkout (${path})" "${head}"
	[[ ${head} == "${medre_ref}" ]] ||
		SC_FAIL "the medre core checkout drifted from its pin" \
			"checkout HEAD ${head} != sources.lock.json ${medre_ref}" $'\n'"REQUIREMENT FOR THE RIG: python3 -m medre_lab docker prepare reconciles checkouts onto the recorded selection"
	path="$(athead_source_path "${adapter}")"
	if [[ ! -d ${path} ]]; then
		SC_FAIL "the pinned ${adapter} checkout is missing (${path})" \
			"REQUIREMENT FOR THE RIG: python3 -m medre_lab docker prepare clones every pinned checkout and records the paths in ${LAB_ROOT}/.env"
	fi
	ATHEAD_ADAPTER_SRC="${path}"
	head="$(git -C "${path}" rev-parse HEAD 2>/dev/null)" ||
		SC_FAIL "cannot read the HEAD of the ${adapter} checkout (${path})" "${head}"
	[[ ${head} == "${adapter_ref}" ]] ||
		SC_FAIL "the ${adapter} checkout drifted from its pin" \
			"checkout HEAD ${head} != sources.lock.json ${adapter_ref}" $'\n'"REQUIREMENT FOR THE RIG: python3 -m medre_lab docker prepare reconciles checkouts onto the recorded selection"
	SC_LOG "at-head checkouts verified: medre @ ${medre_ref}, ${adapter} @ ${adapter_ref}"
}

# --- Probe bootstrap ------------------------------------------------------------
# athead_venv_ensure CACHE_DIR PINS
#   The telegram probe reuses one venv per installation (built INSIDE the
#   probe container by the invoking uid, cached under the gitignored
#   lab/state/ tree). The marker records the pins the venv was built from;
#   any mismatch (or missing interpreter) rebuilds from the checkouts.
athead_venv_ensure() {
	local cache="$1" pins="$2"
	if [[ -x ${cache}/venv/bin/python ]] &&
		[[ "$(cat "${cache}/.pins" 2>/dev/null || true)" == "${pins}" ]]; then
		return 0
	fi
	rm -rf "${cache}/venv" "${cache}/.pins" 2>/dev/null ||
		SC_FAIL "cannot rebuild the telegram probe venv cache (${cache})" \
			"stale files are not removable by the invoking uid (leftovers from a root-owned run?); fix with: rm -rf ${cache}"
	docker run --rm --network "${DISCORD_FAKE_NETWORK}" \
		--user "$(id -u):$(id -g)" -e PYTHONUNBUFFERED=1 \
		-v "${cache}:/cache" \
		-v "${ATHEAD_MEDRE_SRC}:/src/medre:ro" \
		-v "${ATHEAD_ADAPTER_SRC}:/src/adapter:ro" \
		"${FAKE_PROBE_IMAGE}" \
		bash -c 'set -euo pipefail
			python3 -m venv /cache/venv
			# pip builds local directory sources IN-TREE (egg_info is written
			# into the project), which a read-only qualification mount cannot
			# host: build from container-local copies; the mounts stay read-only
			# and the container is discarded either way.
			rm -rf /tmp/build-medre /tmp/build-adapter
			cp -a /src/medre/. /tmp/build-medre
			cp -a /src/adapter/. /tmp/build-adapter
			/cache/venv/bin/pip install --no-cache-dir --quiet /tmp/build-medre /tmp/build-adapter
			printf "%s\n" "$1" > /cache/.pins' bash "${pins}" ||
		SC_FAIL "building the telegram probe venv failed" \
			"the probe venv installs the pinned medre core + adapter from their checkouts (the SDK versions ride the adapter's own pins); PyPI must be reachable from the probe container" $'\n'"cache: ${cache}"
}

# athead_run LEG PROBE-HOST-PATH [ARGS...]
#   Boots the pinned adapter at its held head in a one-shot container and
#   performs the scenario's drive. The probe's last successful line is
#   "ATHEAD-OK {json facts}"; any other outcome is a FAIL carrying the
#   probe's output. Sets ATHEAD_PROBE_OUT and ATHEAD_PROBE_FACTS.
athead_run() {
	local leg="$1" probe="$2"
	shift 2
	local -a docker_args=(run --rm --network "${DISCORD_FAKE_NETWORK}" -e PYTHONUNBUFFERED=1)
	local -a cmd
	if [[ ${leg} == telegram ]]; then
		local cache="${LAB_ROOT}/${FAKE_LEG_VENVS}/telegram"
		mkdir -p "${cache}"
		athead_venv_ensure "${cache}" "${ATHEAD_MEDRE_REF} ${ATHEAD_ADAPTER_REF}"
		docker_args+=(--user "$(id -u):$(id -g)")
		docker_args+=(-v "${cache}:/cache")
		cmd=(bash -c 'set -euo pipefail
			exec /cache/venv/bin/python /probe/probe.py "$@"' bash "$@")
		docker_args+=(
			-v "${ATHEAD_MEDRE_SRC}:/src/medre:ro"
			-v "${ATHEAD_ADAPTER_SRC}:/src/adapter:ro")
	else
		if [[ ! -f ${LAB_ROOT}/${DISCORD_CA_FILE} ]]; then
			SC_FAIL "no discord redirect CA material at ${LAB_ROOT}/${DISCORD_CA_FILE}" \
				"REQUIREMENT FOR THE RIG: lab/fakes/discord/gen-certs.sh generates it and lab/up.sh runs it before the TLS front starts (the front fails closed without the pair); the probe trusts this CA exactly like lab/config/medre-adapter-discord.yaml records"
		fi
		docker_args+=(
			--add-host "discord.com:${DISCORD_FRONT_IP}"
			-v "${LAB_ROOT}/${DISCORD_CA_FILE}:/usr/local/share/ca-certificates/lab-discord-fake-ca.crt:ro"
			-v "${ATHEAD_MEDRE_SRC}:/src/medre:ro"
			-v "${ATHEAD_ADAPTER_SRC}:/src/adapter:ro")
		# The redirect recipe's trust line (update-ca-certificates), then an
		# EPHEMERAL per-run venv: the bootstrap needs root for the trust
		# store, so nothing it writes may land on the host.
		cmd=(bash -c 'set -euo pipefail
			update-ca-certificates >/dev/null
			python3 -m venv /tmp/venv
			# Same in-tree-build rule as the telegram venv cache: pip wants to
			# write egg_info into the project, so install container-local
			# copies; the read-only mounts keep the pinned bytes unpolluted.
			rm -rf /tmp/build-medre /tmp/build-adapter
			cp -a /src/medre/. /tmp/build-medre
			cp -a /src/adapter/. /tmp/build-adapter
			/tmp/venv/bin/pip install --no-cache-dir --quiet /tmp/build-medre /tmp/build-adapter
			exec /tmp/venv/bin/python /probe/probe.py "$@"' bash "$@")
	fi
	local probe_out status
	# A `set -e` caller would die before SC_FAIL can print the evidence, so
	# the run is captured in condition position (set -e suppressed there) and
	# the status inspected afterwards.
	if probe_out="$(docker "${docker_args[@]}" \
		-v "${probe}:/probe/probe.py:ro" \
		"${FAKE_PROBE_IMAGE}" "${cmd[@]}" 2>&1)"; then
		status=0
	else
		status=$?
	fi
	if ((status != 0)) || ! grep -q '^ATHEAD-OK ' <<<"${probe_out}"; then
		SC_FAIL "the at-head ${leg} probe failed (exit ${status})" \
			"${probe_out}" $'\n'"the probe drives the pinned adapter at its held head against the fake; a failure here is the drive, not an assertion"
	fi
	ATHEAD_PROBE_OUT="${probe_out}"
	ATHEAD_PROBE_FACTS="$(grep '^ATHEAD-OK ' <<<"${probe_out}" | tail -1 | sed 's/^ATHEAD-OK //')"
	SC_LOG "at-head ${leg} probe completed: ${ATHEAD_PROBE_FACTS}"
}

# athead_facts PROBE-OUT: re-derive ATHEAD_PROBE_FACTS in the caller's shell.
# capture() runs athead_run in a command-substitution subshell, so the facts
# variable athead_run sets does not survive the capture; a scenario that
# needs the probe's facts calls this with the captured output. Fails loudly
# when the output carries no ATHEAD-OK line (the drive cannot have happened).
athead_facts() {
	ATHEAD_PROBE_FACTS="$(grep '^ATHEAD-OK ' <<<"$1" | tail -1 | sed 's/^ATHEAD-OK //')" ||
		SC_FAIL "the at-head probe output has no ATHEAD-OK facts line" "$1"
	[[ -n ${ATHEAD_PROBE_FACTS} ]] ||
		SC_FAIL "the at-head probe recorded no ATHEAD-OK facts" "$1"
}

# --- Evidence capture -----------------------------------------------------------
# The at-head probe (in-container) drives the adapter; EVERY scenario
# assertion runs here on the host against the fake's recorded control log via
# lab/fake_assert.py — a polling check prints one evidence JSON line and
# exits nonzero while its condition is unmet (deadline-bounded).
fake_assert() { # LEG CHECK [ARG=VALUE...]
	local leg="$1" check="$2"
	shift 2
	local -a args=()
	local arg
	for arg in "$@"; do
		args+=(--arg "${arg}")
	done
	python3 "${SCENARIO_DIR}/lib/fake_assert.py" "${leg}" "${check}" \
		--deadline "${FAKE_WAIT_SECONDS}" "${args[@]+"${args[@]}"}"
}
