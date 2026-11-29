#!/usr/bin/env bash
# =============================================================================
# Phase 3B bridge bring-up (openHop radio overlay + MEDRE + MeshC).
#
# Topology (all on private compose networks, no host ports):
#
#   virtual MC peer (SDK) --TCP 5000--> openhop-repeater-b --+
#                                                             | modem relay (lab)
#   MEDRE (meshcore) --TCP 5000--------> openhop-repeater-a --+
#                                                             | TCP 4403
#                             meshtasticd-c-medre -- MeshC -- meshtasticd-c-peer
#
# MEDRE is the ONLY client of companion A and the only API client of
# meshtasticd-c-medre; the virtual MC peer is the ONLY client of companion
# B and the observer the only API client of meshtasticd-c-peer.
#
# The repeater configs (identities, credentials) are the SAME ones the
# Phase 3A virtual-radio profile generates: they are per-instance
# credentials in the gitignored lab/state tree, reused so the bridge rig and
# the packet-proof rig describe the same two nodes.
#
# Usage: lab/openhop-bridge/bridge_up.sh [--skip-build]
# =============================================================================
set -euo pipefail

LAB_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${LAB_ROOT}"
umask 077

# --- Project-wide rig authority -------------------------------------------------
# Every path that can change the lab's Docker state takes THIS lock, so two
# runs - in the same checkout or in two different ones - never mutate the same
# Compose project at the same time. The lock file is named after the Compose
# project and the invoking uid, so the authority is shared by every checkout
# that drives the same project. The Python side (medre_lab/rig_lock.py)
# derives the identical path and takes the identical lock, so the CLI and the
# shell exclude each other. A holder passes the authority to its children
# through MEDRE_LAB_RIG_LOCK_HELD, so a bring-up started by a holder does not
# wait for the lock it already holds.
rig_lock_path() {
	python3 -c 'import os,re,tempfile;name=os.environ.get("COMPOSE_PROJECT_NAME") or "medre-lab";name=re.sub(r"[^A-Za-z0-9_.-]","_",name);print(os.path.join(tempfile.gettempdir(),"medre-lab-rig-"+name+"-"+str(os.getuid())+".lock"))'
}
rig_lock_acquire() {
	if [[ ${MEDRE_LAB_RIG_LOCK_HELD:-0} == "1" ]]; then
		return 0
	fi
	if ! command -v flock >/dev/null 2>&1; then
		echo "ERROR: flock(1) is required to serialize rig changes" >&2
		return 1
	fi
	local path wait_seconds
	path="$(rig_lock_path)"
	wait_seconds="${MEDRE_LAB_RIG_LOCK_WAIT:-300}"
	(umask 077 && : >>"${path}") || {
		echo "ERROR: cannot create the rig lock ${path}" >&2
		return 1
	}
	exec {MEDRE_LAB_RIG_LOCK_FD}>"${path}" || {
		echo "ERROR: cannot open the rig lock ${path}" >&2
		return 1
	}
	if ! flock -w "${wait_seconds}" "${MEDRE_LAB_RIG_LOCK_FD}"; then
		echo "ERROR: another lab run holds the rig authority (${path});" >&2
		echo "       stop it, or raise MEDRE_LAB_RIG_LOCK_WAIT to wait longer" >&2
		return 1
	fi
	export MEDRE_LAB_RIG_LOCK_HELD=1
	return 0
}
rig_lock_acquire || exit 1


SKIP_BUILD=0
if [[ ${1:-} == "--skip-build" ]]; then
	SKIP_BUILD=1
fi

COMPOSE=(docker compose --profile openhop-bridge)
LOG_DIR="lab/logs/openhop-bridge"
TS="$(date +%Y%m%d-%H%M%S)"

log() { printf '\n=== %s ===\n' "$*"; }

# --- Failure handling ----------------------------------------------------------
# A failed bridge bring-up must not leave a half-started rig behind: the
# services THIS run started are released and their logs are captured for the
# record. The containers that were already running when the bring-up began
# are left untouched.
PRE_EXISTING_CONTAINERS=""

record_pre_existing_containers() {
	PRE_EXISTING_CONTAINERS="$(docker ps --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME:-medre-lab}" --format '{{.Names}}' 2>/dev/null || true)"
}

# The containers this run started: the ones that were not running before.
started_by_this_run() {
	local candidate
	while read -r candidate; do
		[[ -n ${candidate} ]] || continue
		if ! grep -qxF "${candidate}" <<<"${PRE_EXISTING_CONTAINERS}"; then
			printf '%s\n' "${candidate}"
		fi
	done
}

capture_failure_diagnostics() {
	local reason=${1:-} dir="${LOG_DIR}/failure-${TS}" name names
	mkdir -p "${dir}" 2>/dev/null || return 0
	chmod 0700 "${dir}" 2>/dev/null || true
	if [[ -n ${reason} ]]; then
		printf '%s\n' "${reason}" >"${dir}/reason.txt"
	fi
	names="$(started_by_this_run)"
	if [[ -z ${names} ]]; then
		return 0
	fi
	printf '%s\n' "${names}" >"${dir}/containers.txt"
	while read -r name; do
		[[ -n ${name} ]] || continue
		docker logs "${name}" >"${dir}/${name}.log" 2>&1 || true
	done <<<"${names}"
	while read -r name; do
		[[ -n ${name} ]] || continue
		docker rm -f "${name}" >/dev/null 2>&1 || true
	done <<<"${names}"
}

on_unexpected_failure() {
	local status=$?
	trap - ERR
	capture_failure_diagnostics "command failed with status ${status}"
	exit "${status}"
}
trap on_unexpected_failure ERR

die() {
	echo "ERROR: $*" >&2
	capture_failure_diagnostics "ERROR: $*"
	exit 1
}

# --- Environment ------------------------------------------------------------
[[ -f .env ]] || die "Run 'medre-lab docker prepare' first"
# shellcheck disable=SC1091
source .env
CURRENT_LOCK_SHA256="$(python3 -c 'import hashlib; from pathlib import Path; print(hashlib.sha256(Path("sources.lock.json").read_bytes()).hexdigest())')"
[[ ${LAB_SOURCE_LOCK_SHA256:-} == "${CURRENT_LOCK_SHA256}" ]] ||
	die "Prepared sources differ from sources.lock.json; run medre-lab docker prepare"
: "${LAB_SOURCE_MANIFEST_OPENHOP:?Run medre-lab docker prepare first}"

for dir in "${OPENHOP_CORE_SRC}" "${OPENHOP_REPEATER_SRC}" "${MEDRE_OPENHOP_SRC}" "${MEDRE_MESHCORE_SRC}" "${MEDRE_MESHTASTIC_OPENHOP_SRC}"; do
	[[ -d ${dir} ]] || die "source checkout ${dir} is missing"
done

OPENHOP_CORE_REF_HEAD="$(git -C "${OPENHOP_CORE_SRC}" rev-parse HEAD)"
export OPENHOP_CORE_REF="${OPENHOP_CORE_REF_HEAD}"
OPENHOP_REPEATER_REF_HEAD="$(git -C "${OPENHOP_REPEATER_SRC}" rev-parse HEAD)"
export OPENHOP_REPEATER_REF="${OPENHOP_REPEATER_REF_HEAD}"
MEDRE_OPENHOP_REF_HEAD="$(git -C "${MEDRE_OPENHOP_SRC}" rev-parse HEAD)"
export MEDRE_OPENHOP_REF="${MEDRE_OPENHOP_REF_HEAD}"
MEDRE_MESHCORE_REF_HEAD="$(git -C "${MEDRE_MESHCORE_SRC}" rev-parse HEAD)"
export MEDRE_MESHCORE_REF="${MEDRE_MESHCORE_REF_HEAD}"
MEDRE_MESHTASTIC_OPENHOP_REF_HEAD="$(git -C "${MEDRE_MESHTASTIC_OPENHOP_SRC}" rev-parse HEAD)"
export MEDRE_MESHTASTIC_OPENHOP_REF="${MEDRE_MESHTASTIC_OPENHOP_REF_HEAD}"
echo "pinned source checkouts:"
echo "  openhop_core:       ${OPENHOP_CORE_REF}"
echo "  openhop_repeater:   ${OPENHOP_REPEATER_REF}"
echo "  medre (openhop):    ${MEDRE_OPENHOP_REF}"
echo "  adapter_meshcore:   ${MEDRE_MESHCORE_REF}"
echo "  adapter_meshtastic: ${MEDRE_MESHTASTIC_OPENHOP_REF}"

python3 lab/check_source_mounts.py "${LAB_SOURCE_MANIFEST_OPENHOP}" --host-only --lock sources.lock.json ||
	die "openHop source provenance check failed"

# --- Build ------------------------------------------------------------------
if ((! SKIP_BUILD)); then
	log "Building images (openhop repeater + medre openhop)"
	"${COMPOSE[@]}" build openhop-radio-relay openhop-repeater medre-openhop-bridge openhop-mesh-c-medre

fi
python3 lab/openhop_image_pins.py --repeater medre-lab/openhop-repeater:latest \
	--medre medre-lab/medre-openhop-dev:latest

# --- Generated configs ------------------------------------------------------
# Refuse to contend with any existing single-client owner.
for holder in medre-lab-medre-openhop-bridge medre-lab-medre-openhop-fault medre-lab-medre-openhop medre-lab-medre-normal medre-lab-mesh-c-medre medre-lab-mesh-c-peer; do
	if [[ $(docker inspect -f '{{.State.Running}}' "${holder}" 2>/dev/null || true) == true ]]; then
		die "${holder} is running; bring the existing rig down first"
	fi
done
rm -f lab/state/last-bringup.json
record_pre_existing_containers
log "Generating the bridge configs into lab/state/config/"
python3 lab/tools/openhop_config_render.py openhop-bridge

# The expected openHop wire prefix on the direction-2 arrival is repeater
# A's COMPANION node name (the sending side stamps it on the wire).
EXPECT_PREFIX="$(
	python3 - <<'PYPREFIX'
import yaml

with open("lab/state/config/openhop-radio-repeater-a.yaml", encoding="utf-8") as handle:
    config = yaml.safe_load(handle)
for companion in config["identities"]["companions"]:
    print(f"{companion['settings']['node_name']}: ")
PYPREFIX
)"
echo "  expected direction-2 wire prefix: ${EXPECT_PREFIX}"
export OPENHOP_BRIDGE_EXPECT_PREFIX="${EXPECT_PREFIX}"

# --- Bring-up ---------------------------------------------------------------
log "Starting the virtual radio relay and the two openHop repeaters"
"${COMPOSE[@]}" up -d --no-build openhop-radio-relay openhop-repeater-a openhop-repeater-b

log "Starting the MeshC sim nodes"
"${COMPOSE[@]}" up -d --no-build openhop-mesh-c-medre openhop-mesh-c-peer

# --- MeshC channel configuration --------------------------------------------
# The MeshC sim nodes must share a channel-0 secret so MEDRE's relayed text
# and the peer node's injection are mutually decryptable. Both nodes get the
# same lab values, exactly like the normal profile does.
log "Configuring the MeshC channels (primary + secondary)"
# shellcheck disable=SC1091
source lab/config/meshnet.env
for node in meshtasticd-c-medre meshtasticd-c-peer; do
	for entry in \
		"0 name ${MESH_C_PRIMARY_NAME}" \
		"0 psk ${MESH_C_PRIMARY_PSK}" \
		"${MESH_C_SECONDARY_INDEX} name ${MESH_C_SECONDARY_NAME}" \
		"${MESH_C_SECONDARY_INDEX} psk ${MESH_C_SECONDARY_PSK}"; do
		read -r idx key value <<<"${entry}"
		ok=0
		for attempt in 1 2 3; do
			if "${COMPOSE[@]}" run --rm --no-deps openhop-bridge-probe \
				python3 -m meshtastic --timeout 25 --host "${node}" \
				--ch-set "${key}" "${value}" --ch-index "${idx}" >/dev/null 2>&1; then
				ok=1
				break
			fi
			echo "  [retry ${attempt}] ch-set ${key} on ${node} idx ${idx} failed"
			sleep 5
		done
		((ok == 1)) || die "channel configuration failed for ${node} (index ${idx}, ${key})"
	done
done

log "Starting MEDRE (meshcore -> openhop-repeater-a, meshtastic -> meshtasticd-c-medre)"
"${COMPOSE[@]}" up -d --no-build medre-openhop-bridge

# Every health wait has an exact total budget: the Docker request itself is
# bounded, and the wait cannot run past the deadline it was given.
wait_healthy() {
	local container=$1 limit=$2 deadline state remaining status=0
	deadline=$((SECONDS + limit))
	while ((SECONDS < deadline)); do
		remaining=$((deadline - SECONDS))
		if ((remaining > 5)); then
			remaining=5
		fi
		state="$(timeout "${remaining}s" docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}starting{{end}}' "${container}" 2>/dev/null || echo missing)"
		case "${state}" in
		healthy)
			echo "  ${container}: healthy"
			return 0
			;;
		unhealthy)
			status=2
			break
			;;
		missing)
			status=3
			break
			;;
		esac
		sleep 5
	done
	case "${status}" in
	0) return 0 ;;
	2) die "${container} became unhealthy" ;;
	3) die "${container} container is absent (crashed?)" ;;
	*) die "${container} did not become healthy within ${limit}s" ;;
	esac
}

wait_healthy medre-lab-openhop-radio-relay 120
wait_healthy medre-lab-openhop-repeater-a 240
wait_healthy medre-lab-openhop-repeater-b 240
wait_healthy medre-lab-openhop-mesh-c-medre 240
wait_healthy medre-lab-openhop-mesh-c-peer 240
wait_healthy medre-lab-medre-openhop-bridge 240
python3 lab/openhop_image_pins.py --running --repeater medre-lab-openhop-repeater-a \
	--repeater medre-lab-openhop-repeater-b --medre medre-lab-medre-openhop-bridge
python3 lab/check_source_mounts.py "${LAB_SOURCE_MANIFEST_OPENHOP}" \
	--openhop-bridge

# Process liveness is weaker than adapter readiness. Use only log lines
# from the current process, and wait for both endpoints to connect.
log "Waiting for the MEDRE adapter sessions to attach"
bridge=medre-lab-medre-openhop-bridge
ready=0
deadline=$((SECONDS + 240))
while ((SECONDS < deadline)); do
	started_at="$(timeout 5s docker inspect -f '{{.State.StartedAt}}' "${bridge}")" || {
		sleep 1
		continue
	}
	if startup="$(timeout 5s docker logs --since "${started_at}" "${bridge}" 2>&1)" &&
		PYTHONPATH=lab/tools python3 -c 'import sys; from openhop_observe import bridge_adapters_ready; sys.exit(not bridge_adapters_ready(sys.stdin.read()))' <<<"${startup}" &&
		[[ "$(timeout 5s docker inspect -f '{{.State.Running}} {{.State.StartedAt}}' "${bridge}")" == "true ${started_at}" ]]; then
		((SECONDS < deadline)) && ready=1
		break
	fi
	sleep 1
done
((ready)) || die "MEDRE did not connect both adapters within 240s"

mkdir -p "${LOG_DIR}"
chmod 0700 "${LOG_DIR}"
docker logs medre-lab-openhop-radio-relay >"${LOG_DIR}/relay-${TS}.log" 2>&1 || true
docker logs medre-lab-openhop-repeater-a >"${LOG_DIR}/repeater-a-${TS}.log" 2>&1 || true
docker logs medre-lab-openhop-repeater-b >"${LOG_DIR}/repeater-b-${TS}.log" 2>&1 || true
docker logs medre-lab-medre-openhop-bridge >"${LOG_DIR}/medre-openhop-bridge-${TS}.log" 2>&1 || true

# --- Version record ----------------------------------------------------------
# The pins live in the shared "openhop_sources" section (all openHop rigs
# use the same checkouts); the bridge section describes THIS rig. Both
# REPLACE any earlier section of the same name (lab/version_record.py), so
# the record never carries a stale section from a previous bring-up.
# lab/openhop_pins.py derives the pins from the source manifest AND the
# live checkouts, and classifies each as upstream or local-unpushed.
python3 lab/openhop_pins.py "${LAB_SOURCE_MANIFEST_OPENHOP}" \
	--record lab/VERSION >/dev/null ||
	die "could not record the openHop pins"

# The image IDs are the ones that actually ran; the build args are the ones
# the images were built with.
OPENHOP_IMAGE_ID="$(docker inspect --format '{{.Image}}' medre-lab-openhop-repeater-a)"
MEDRE_IMAGE_ID="$(docker inspect --format '{{.Image}}' medre-lab-medre-openhop-bridge)"
RELAY_IMAGE_ID="$(docker inspect --format '{{.Image}}' medre-lab-openhop-radio-relay)"

python3 lab/version_record.py set openhop_bridge <<EOF
  source_pins: see the openhop_sources section (the SAME checkouts this rig builds and runs from)
  image_openhop: medre-lab/openhop-repeater:latest (${OPENHOP_IMAGE_ID}; lab/openhop/Dockerfile; local checkouts installed in order: openhop_core, then openhop_repeater)
  image_medre: medre-lab/medre-openhop-dev:latest (${MEDRE_IMAGE_ID}; lab/medre-openhop/Dockerfile; medre 0.2.3 + meshcore 0.2.0 + meshtastic 0.2.1)
  image_relay: medre-lab/openhop-radio-relay:latest (${RELAY_IMAGE_ID}; lab/openhop-radio/Dockerfile; lab-owned asyncio service speaking the openHop Modem protocol)
  build_args: OPENHOP_CORE_REF=${OPENHOP_CORE_REF} OPENHOP_REPEATER_REF=${OPENHOP_REPEATER_REF} (the exact HEAD SHAs of the checkouts named in openhop_sources)
  topology: MEDRE (meshcore -> openhop-repeater-a:5000, meshtastic -> meshtasticd-c-medre:4403) on the openhop-radio + mesh-c networks (no host-published MeshC API ports)
  route: openhop-a <-> radio-c, bidirectional, enabled in the direct bridge config and its fault-spliced variant
  radio: VIRTUAL (the lab relay simulates the RF medium; the MeshCore packets crossing it are real)
  evidence: lab/logs/openhop-bridge/ (bridge-proof.json, evidence-mc-to-mesh.json, evidence-mesh-to-mc.json, verdict.json)
EOF
# Drop the legacy key name and any duplicated keys a previous bring-up left
# behind, so the record carries exactly one section per rig.
python3 lab/version_record.py remove openhop_bridge_profile lab/VERSION
python3 lab/version_record.py compact lab/VERSION

# --- Last-bringup record ------------------------------------------------------
# The bridge bring-up is a bring-up: it records the topology and the lock
# content it ran with, so a later 'medre-lab preset save' describes the rig
# that is actually up (the record was removed at the start of this run).
log "Recording lab/state/last-bringup.json (topology openhop-radio)"
record_args=()
if ((SKIP_BUILD)); then
	record_args+=("--flag=--skip-build")
fi
python3 lab/last_bringup.py --topology openhop-radio \
	--expected-lock-sha256 "${CURRENT_LOCK_SHA256}" "${record_args[@]}" >/dev/null ||
	die "could not record lab/state/last-bringup.json"

log "openHop bridge profile is UP"
cat <<EOF
  repeater A:   medre-lab-openhop-repeater-a (MEDRE is its only companion client)
  repeater B:   medre-lab-openhop-repeater-b (the virtual MC peer is its only companion client)
  relay:        medre-lab-openhop-radio-relay (openHop Modem protocol, private network only)
  MEDRE:        medre-lab-medre-openhop-bridge
  MeshC nodes:  medre-lab-openhop-mesh-c-medre (MEDRE's API client), medre-lab-openhop-mesh-c-peer (observer)
  Proof:        lab/openhop-bridge/bridge_proof.sh
  Teardown:     lab/down.sh
EOF
