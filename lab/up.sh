#!/usr/bin/env bash
# =============================================================================
# hardware-lab bring-up: synapse -> provision -> relay auth/cross-signing ->
# meshtasticd node pairs + channels -> relays -> smoke test.
#
# Topology: meshnet AlphaLab = meshtasticd-a + meshtasticd-a-peer (mmrelay-a);
# meshnet BetaLab = meshtasticd-b + meshtasticd-b-peer (mmrelay-b). The relay
# connects only to its primary node; lab-tools injects/witnesses via peers.
#
# Idempotent: safe to re-run; existing state (credentials, rooms, volumes) is
# reused. Use lab/reset.sh for a clean slate.
#
# Usage: lab/up.sh [--reset] [--skip-build] [--skip-smoke] [--with-medre] [--normal] [--openhop] [--openhop-radio] [--websocket] [--session]
# =============================================================================
set -euo pipefail

LAB_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${LAB_ROOT}"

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

DO_RESET=0
SKIP_BUILD=0
SKIP_SMOKE=0
WITH_MEDRE=0
WITH_NORMAL=0
WITH_OPENHOP=0
WITH_OPENHOP_RADIO=0
WITH_WEBSOCKET=0
WITH_SESSION=0
FLAGS=()
for arg in "$@"; do
	FLAGS+=("${arg}")
	case "${arg}" in
	--reset) DO_RESET=1 ;;
	--skip-build) SKIP_BUILD=1 ;;
	--skip-smoke) SKIP_SMOKE=1 ;;
	--with-medre) WITH_MEDRE=1 ;;
	--normal) WITH_NORMAL=1 ;;
	--openhop) WITH_OPENHOP=1 ;;
	--openhop-radio) WITH_OPENHOP_RADIO=1 ;;
	--websocket) WITH_WEBSOCKET=1 ;;
	--session) WITH_SESSION=1 ;;
	*)
		echo "Unknown option: ${arg}" >&2
		echo "Usage: lab/up.sh [--reset] [--skip-build] [--skip-smoke] [--with-medre] [--normal] [--openhop] [--openhop-radio] [--websocket] [--session]" >&2
		exit 2
		;;
	esac
done

if ((WITH_MEDRE)) && ((WITH_NORMAL)); then
	echo "ERROR: --with-medre and --normal are mutually exclusive" >&2
	exit 2
fi

# The openHop profile is exclusive with the other MEDRE topologies:
# medre-openhop owns the meshtasticd-c-medre node (one API client per
# node), and the openHop repeater's companion accepts exactly one client
# at a time. Running two MEDRE instances against the same rig would
# double-book that node and make the companion's single-client rule
# ambiguous.
if ((WITH_OPENHOP)) && ((WITH_MEDRE || WITH_NORMAL)); then
	echo "ERROR: --openhop is mutually exclusive with --with-medre and --normal" >&2
	exit 2
fi

# The virtual-radio profile is a STANDALONE rig of its own: the lab relay
# holds EXACTLY two client slots (the two repeaters' radios), and each
# repeater's companion holds exactly one client. It therefore cannot share
# a rig with any other profile.
if ((WITH_OPENHOP_RADIO)) && ((WITH_OPENHOP || WITH_MEDRE || WITH_NORMAL)); then
	echo "ERROR: --openhop-radio is mutually exclusive with --openhop, --with-medre and --normal" >&2
	exit 2
fi

# The WebSocket qualification rig is STANDALONE: its meshtasticd node is
# dedicated to the qualification client (the radio's WebSocket endpoint
# serves ONE client and evicts with 4001), and it needs no Matrix rig at
# all. Sharing a bring-up with another topology would blur which client
# owns the slot.
if ((WITH_WEBSOCKET)) &&
	((WITH_OPENHOP_RADIO || WITH_OPENHOP || WITH_MEDRE || WITH_NORMAL || WITH_SESSION)); then
	echo "ERROR: --websocket is mutually exclusive with --openhop-radio, --openhop, --with-medre, --normal and --session" >&2
	exit 2
fi

# The Session Communities qualification rig is STANDALONE: its SOGS server
# owns the private session network and the loopback publish belongs to the
# qualification client alone. It needs no Synapse, no radios and no relays.
if ((WITH_SESSION)) &&
	((WITH_OPENHOP_RADIO || WITH_OPENHOP || WITH_MEDRE || WITH_NORMAL || WITH_WEBSOCKET)); then
	echo "ERROR: --session is mutually exclusive with --openhop-radio, --openhop, --with-medre, --normal and --websocket" >&2
	exit 2
fi

EXPECTED_BRANCH=""
MMRELAY_SRC="${MMRELAY_SRC:-${LAB_ROOT}/sources/mmrelay}"
SYNAPSE_CONTAINER="medre-lab-synapse"
TS="$(date +%Y%m%d-%H%M%S)"
LOG_DIR="lab/logs"

log() { printf '\n=== %s ===\n' "$*"; }

# --- Failure handling ----------------------------------------------------------
# A failed bring-up must not leave a half-started rig behind. The services
# THIS run started are released and their logs are captured for the record;
# the containers that were already running when the bring-up began are left
# untouched, so a failed re-run never tears down a rig it did not start.
PRE_EXISTING_CONTAINERS=""
# Nothing of this run can be running before the pre-existing snapshot is
# taken: every earlier step is a read-only check, so a die before it must
# not consult docker at all.
PRE_DOCKER_PHASE=0

record_pre_existing_containers() {
	PRE_EXISTING_CONTAINERS="$(docker ps --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME:-medre-lab}" --format '{{.Names}}' 2>/dev/null || true)"
	PRE_DOCKER_PHASE=1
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
	local reason=${1:-} dir="${LOG_DIR}/bringup-failure-${TS}" name names
	mkdir -p "${dir}" 2>/dev/null || return 0
	chmod 0700 "${dir}" 2>/dev/null || true
	if [[ -n ${reason} ]]; then
		printf '%s\n' "${reason}" >"${dir}/reason.txt"
	fi
	# The listing is a probe like any other docker call: it must tolerate
	# the daemon failing (the handler runs under the caller's set -e) and
	# stay out of pre-docker refusals entirely.
	names=""
	if ((PRE_DOCKER_PHASE)); then
		names="$(docker ps --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME:-medre-lab}" --format '{{.Names}}' 2>/dev/null | started_by_this_run || true)"
	fi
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

# --- Bring-up records ----------------------------------------------------------
# lab/state/last-bringup.json names the CHOICES of the last completed
# bring-up (topology + flags) and the sources.lock.json content hash it
# was provisioned from. medre-lab preset save consumes it; generated
# state (tokens, rooms) is deliberately not part of the record. The same
# call updates the per-lane record (lab/state/BRINGUP.json), which keeps
# one entry per topology naming when that lane last came up, at which
# source and image pins, on which host; entries persist across lane
# switches. The record is lab state: a normal bring-up leaves the
# checkout clean, and the committed lab/BRINGUP.json is its schema
# fixture. Both records are written on every exit path that leaves a
# rig UP (the opt-in profiles exit early, so each one records on its
# own).
write_last_bringup_record() {
	local topology="base"
	if ((WITH_MEDRE)); then
		topology="stress"
	elif ((WITH_NORMAL)); then
		topology="normal"
	elif ((WITH_OPENHOP)); then
		topology="openhop"
	elif ((WITH_OPENHOP_RADIO)); then
		topology="openhop-radio"
	elif ((WITH_WEBSOCKET)); then
		topology="websocket"
	elif ((WITH_SESSION)); then
		topology="session"
	fi
	log "Recording lab/state/last-bringup.json (topology ${topology})"
	local -a record_args=()
	local flag
	for flag in "${FLAGS[@]}"; do
		record_args+=("--flag=${flag}")
	done
	python3 lab/last_bringup.py --topology "${topology}" \
		--expected-lock-sha256 "${BRINGUP_LOCK_SHA256}" "${record_args[@]}" >/dev/null ||
		die "could not record lab/state/last-bringup.json"

	# The lane record's pins are the values this path already verified and
	# printed; nothing is probed anew. Each topology names the pins that
	# define ITS rig (see the matching lab/VERSION sections).
	local -a lane_args=()
	case "${topology}" in
	base | stress | normal)
		if [[ -z ${HEAD_SHA} ]]; then
			die "mmrelay checkout has no HEAD to record; the lane record cannot name what the rig ran on"
		fi
		lane_args+=(
			"--pin=mmrelay_head=${HEAD_SHA}"
			"--pin=medre_core=${MEDRE_CORE_REF}"
			"--pin=medre_matrix=${MEDRE_MATRIX_REF}"
			"--pin=meshtasticd_base=${MESHTASTICD_REF}"
			"--pin=meshtasticd_firmware=${MESHTASTICD_FIRMWARE}"
			"--pin=meshtasticd_image_id=${MESHTASTICD_IMAGE_ID}"
			"--pin=synapse_base=${SYNAPSE_REF}"
			"--pin=synapse_image_id=${SYNAPSE_IMAGE_ID}"
		)
		# A fetched sources checkout sits detached at its pin, where
		# --show-current is empty; the record refuses empty pin values,
		# so the branch pin rides along only when a branch exists.
		if [[ -n ${BRANCH} ]]; then
			lane_args+=("--pin=mmrelay_branch=${BRANCH}")
		fi
		if [[ ${topology} != base ]]; then
			lane_args+=(
				"--pin=medre_meshtastic=$(git -C "${MEDRE_MESHTASTIC_SRC}" rev-parse HEAD)"
			)
		fi
		if [[ ${topology} == normal ]]; then
			lane_args+=(
				"--pin=medre_lxmf=$(git -C "${MEDRE_LXMF_SRC}" rev-parse HEAD)"
			)
		fi
		;;
	openhop | openhop-radio)
		lane_args+=(
			"--pin=openhop_core=${OPENHOP_CORE_REF}"
			"--pin=openhop_repeater=${OPENHOP_REPEATER_REF}"
			"--pin=medre_openhop=${MEDRE_OPENHOP_REF}"
			"--pin=adapter_meshcore=${MEDRE_MESHCORE_REF}"
			"--pin=adapter_meshtastic=${MEDRE_MESHTASTIC_OPENHOP_REF}"
		)
		;;
	websocket)
		lane_args+=(
			"--pin=meshtasticd_base=${MESHTASTICD_REF}"
			"--pin=ws_node_image_id=${WS_NODE_IMAGE_ID}"
			"--pin=ws_peer_image_id=${WS_PEER_IMAGE_ID}"
			"--pin=ws_node_firmware=${WS_NODE_FIRMWARE}"
			"--pin=ws_peer_firmware=${WS_PEER_FIRMWARE}"
		)
		;;
	session)
		lane_args+=(
			"--pin=pysogs_ref=${SOGS_REF}"
			"--pin=sogs_base=${SOGS_BASE}"
			"--pin=sogs_debs=${SOGS_DEBS}"
			"--pin=sogs_image_id=${SOGS_IMAGE_ID}"
		)
		;;
	esac
	python3 lab/bringup_record.py --topology "${topology}" \
		--expected-lock-sha256 "${BRINGUP_LOCK_SHA256}" \
		"${record_args[@]}" "${lane_args[@]}" >/dev/null ||
		die "could not record lab/state/BRINGUP.json; a malformed record blocks every lane: preserve and remove it, then retry"
}

# Topology modes are mutually exclusive: BOTH run a medre instance as
# @medre:lab.test, and a simultaneous pair would double-book the bot account
# (two nio sync clients on one device set) and violate the one-api-client-
# per-node rule (the stress relay owns a/b-medre nodes while the normal
# relay owns the c-medre node... and both would fight over room mapping).
if ((WITH_MEDRE)) && ((WITH_NORMAL)); then
	die "--with-medre (stress topology) and --normal (normal-deployment topology) are mutually exclusive"
fi

# --- Environment ------------------------------------------------------------
if [[ ! -f .env ]]; then
	die "Run medre-lab docker prepare before bring-up"
fi
# shellcheck disable=SC1091
source .env
: "${LAB_SOURCE_MANIFEST:?Run medre-lab docker prepare first}"
BRINGUP_LOCK_SHA256="$(python3 -c 'import hashlib; from pathlib import Path; print(hashlib.sha256(Path("sources.lock.json").read_bytes()).hexdigest())')"
[[ ${LAB_SOURCE_LOCK_SHA256:-} == "${BRINGUP_LOCK_SHA256}" ]] ||
	die "Prepared sources differ from sources.lock.json; run medre-lab docker prepare"
if ((WITH_OPENHOP || WITH_OPENHOP_RADIO)); then
	: "${LAB_SOURCE_MANIFEST_OPENHOP:?Run medre-lab docker prepare first}"
	python3 lab/check_source_mounts.py "${LAB_SOURCE_MANIFEST_OPENHOP}" --host-only --lock sources.lock.json ||
		die "openHop source provenance check failed"
	# shellcheck source=lab/openhop/sources.sh
	source lab/openhop/sources.sh
	openhop_select_sources || die "cannot select openHop build inputs"
fi
python3 lab/check_source_mounts.py "${LAB_SOURCE_MANIFEST}" --host-only --lock sources.lock.json
export MMRELAY_SRC="${MMRELAY_SRC:-${LAB_ROOT}/sources/mmrelay}"

if [[ ! -d "${MMRELAY_SRC}/src/mmrelay" ]]; then
	die "MMRELAY_SRC=${MMRELAY_SRC} does not look like an mmrelay checkout"
fi

BRANCH="$(git -C "${MMRELAY_SRC}" branch --show-current || true)"
HEAD_SHA="$(git -C "${MMRELAY_SRC}" rev-parse HEAD || true)"
echo "mmrelay checkout: ${MMRELAY_SRC}"
echo "  branch: ${BRANCH}"
echo "  head:   ${HEAD_SHA}"

# --- medre-adapter-matrix override (every path) --------------------------------
# The mmrelay images bake medre-adapter-matrix from the MEDRE_MATRIX_SRC
# checkout (compose additional context medre-matrix-src; see lab/mmrelay/
# Dockerfile) instead of mmrelay's pyproject pin, and the medre profiles
# mount/shadow the SAME checkout. One source, one revision, everywhere the
# adapter appears. The exact HEAD SHA is exported as the MEDRE_MATRIX_REF
# build arg so a detached checkout is honored verbatim; the ref is resolved
# again inside the build (git+file install) and recorded in the baked
# direct_url.json (vcs_info.commit_id) for in-container verification.
MEDRE_MATRIX_SRC="${MEDRE_MATRIX_SRC:-${LAB_ROOT}/sources/medre-adapter-matrix}"
if [[ ! -d "${MEDRE_MATRIX_SRC}/src/medre" ]]; then
	die "MEDRE_MATRIX_SRC=${MEDRE_MATRIX_SRC} does not look like a medre-adapter-matrix checkout"
fi
MEDRE_MATRIX_REF="$(git -C "${MEDRE_MATRIX_SRC}" rev-parse HEAD)"
export MEDRE_MATRIX_SRC MEDRE_MATRIX_REF
echo "medre-adapter-matrix override: ${MEDRE_MATRIX_SRC}"
echo "  ref:    ${MEDRE_MATRIX_REF} (baked into mmrelay images; mounted for medre)"

# --- medre core override (every path) ------------------------------------------
# The selected core source backs the MEDRE image. Rig-level MMRelay bake
# overrides are separate from qualification of MMRelay's declared dependencies.
MEDRE_CORE_SRC="${MEDRE_CORE_SRC:-${LAB_ROOT}/sources/medre}"
if [[ ! -d "${MEDRE_CORE_SRC}/src/medre" ]]; then
	die "MEDRE_CORE_SRC=${MEDRE_CORE_SRC} does not look like a medre core checkout"
fi
MEDRE_CORE_REF="$(git -C "${MEDRE_CORE_SRC}" rev-parse HEAD)"
export MEDRE_CORE_SRC MEDRE_CORE_REF
echo "medre core override: ${MEDRE_CORE_SRC}"
echo "  ref:    ${MEDRE_CORE_REF} (mounted for medre)"

# --- mmrelay-bake core override (every path) ------------------------------------
# The MMRelay images may bake a different core than the MEDRE mount. Defaults
# to the selected MEDRE core; compatibility with MMRelay's legacy imports is
# a property of the actual selected pair, not a guarantee of this override.
# The bake-pin stamp records its exact ref for in-container provenance.
MMRELAY_BAKE_CORE_SRC="${MMRELAY_BAKE_CORE_SRC:-${MEDRE_CORE_SRC}}"
if [[ ! -d "${MMRELAY_BAKE_CORE_SRC}/src/medre" ]]; then
	die "MMRELAY_BAKE_CORE_SRC=${MMRELAY_BAKE_CORE_SRC} does not look like a medre core checkout"
fi
MMRELAY_BAKE_CORE_REF="$(git -C "${MMRELAY_BAKE_CORE_SRC}" rev-parse HEAD)"
export MMRELAY_BAKE_CORE_SRC MMRELAY_BAKE_CORE_REF
echo "mmrelay-bake core override: ${MMRELAY_BAKE_CORE_SRC}"
echo "  ref:    ${MMRELAY_BAKE_CORE_REF} (baked into mmrelay images only)"

COMPOSE=(docker compose)
RELAYS=(a b)

# Derived images are local build artifacts, not registry images. Fail before
# stopping running services or resetting durable state when reuse is impossible.
if ((SKIP_BUILD)); then
	if ((WITH_OPENHOP_RADIO)); then
		images=(medre-lab/openhop-radio-relay:latest medre-lab/openhop-repeater:latest medre-lab/medre-openhop-dev:latest)
	elif ((WITH_SESSION)); then
		images=(medre-lab/sogs-lab:latest)
	elif ((WITH_WEBSOCKET)); then
		images=(medre-lab/meshtasticd-lab:latest medre-lab/ws-tls-front:latest medre-lab/lab-tools:latest)
	elif ((WITH_OPENHOP)); then
		images=(medre-lab/meshtasticd-lab:latest medre-lab/openhop-repeater:latest medre-lab/medre-openhop-dev:latest)
	else
		images=(medre-lab/synapse-lab:latest medre-lab/meshtasticd-lab:latest medre-lab/mmrelay-dev:latest medre-lab/lab-tools:latest)
		if ((WITH_MEDRE || WITH_NORMAL)); then
			images+=(medre-lab/medre-dev:latest)
		fi
	fi
	for image in "${images[@]}"; do
		docker image inspect "${image}" >/dev/null 2>&1 ||
			die "Missing local wrapper ${image}; rerun without --skip-build"
	done
fi

# --- MEDRE bridge profile -----------------------------------------------------
# Adds: dedicated meshtasticd-a-medre (AlphaLab) + meshtasticd-b-medre
# (BetaLab) nodes and one medre-relay runtime (bot @medre:lab.test, matrix
# adapter + two meshtastic adapters). Every extra step below is gated on
# WITH_MEDRE so a without-profile bring-up is byte-identical to the
# 2-relay topology. Candidate revisions (clones under
# ${LAB_ROOT}/sources/ — see sources/README.md,
# lab/README.md and lab/medre/Dockerfile).
MEDRE_NODES=(meshtasticd-a-medre meshtasticd-b-medre)
MEDRE_BOT_MXID="@medre:lab.test"
NORMAL_NODES=(meshtasticd-c-medre meshtasticd-c-peer)
LXMF_PEER_IDENTITY="lab/state/lxmf/peer.identity"
LXMF_PEER_HASH=""
if ((WITH_MEDRE)); then
	COMPOSE=(docker compose --profile medre)
	MEDRE_CORE_SRC="${MEDRE_CORE_SRC:-${LAB_ROOT}/sources/medre}"
	MEDRE_MATRIX_SRC="${MEDRE_MATRIX_SRC:-${LAB_ROOT}/sources/medre-adapter-matrix}"
	MEDRE_MESHTASTIC_SRC="${MEDRE_MESHTASTIC_SRC:-${LAB_ROOT}/sources/medre-adapter-meshtastic}"
	MEDRE_LXMF_SRC="${MEDRE_LXMF_SRC:-${LAB_ROOT}/sources/medre-adapter-lxmf}"
	for src in "${MEDRE_CORE_SRC}" "${MEDRE_MATRIX_SRC}" "${MEDRE_MESHTASTIC_SRC}"; do
		if [[ ! -d ${src}/src/medre ]]; then
			die "MEDRE source ${src} does not look like a medre checkout/worktree"
		fi
	done
	echo "medre selected source checkouts:"
	echo "  core:       ${MEDRE_CORE_SRC} ($(git -C "${MEDRE_CORE_SRC}" rev-parse --short HEAD))"
	echo "  matrix:     ${MEDRE_MATRIX_SRC} ($(git -C "${MEDRE_MATRIX_SRC}" rev-parse --short HEAD))"
	echo "  meshtastic: ${MEDRE_MESHTASTIC_SRC} ($(git -C "${MEDRE_MESHTASTIC_SRC}" rev-parse --short HEAD))"
	echo "  lxmf:       ${MEDRE_LXMF_SRC} ($(git -C "${MEDRE_LXMF_SRC}" rev-parse --short HEAD)) (image deps only; stress relay never mounts it)"
fi

# --- NORMAL-deployment profile -----------------------------------------------
# The realistic topology: medre-normal gets its OWN meshnet (MeshC/GammaLab
# on docker bridge mesh-c) instead of sharing Alpha/Beta with the mmrelay
# relays, plus a loopback-only LXMF/Reticulum leg inside the container. The
# shared surface is #lab-bridge (ch0) / #lab-bridge-ch2 (ch2); mmrelay-a/b
# map ONLY those two rooms (their four per-meshnet rooms are mapped nowhere).
# Every medre instance in the rig is @medre:lab.test, so this mode ALSO stops
# the stress-profile medre containers (and the stress mode stops this one) —
# a simultaneous stress+normal medre would double-book the bot account and
# the one-api-client-per-node rule.
if ((WITH_NORMAL)); then
	COMPOSE=(docker compose --profile normal)
	MEDRE_CORE_SRC="${MEDRE_CORE_SRC:-${LAB_ROOT}/sources/medre}"
	MEDRE_MATRIX_SRC="${MEDRE_MATRIX_SRC:-${LAB_ROOT}/sources/medre-adapter-matrix}"
	MEDRE_MESHTASTIC_SRC="${MEDRE_MESHTASTIC_SRC:-${LAB_ROOT}/sources/medre-adapter-meshtastic}"
	MEDRE_LXMF_SRC="${MEDRE_LXMF_SRC:-${LAB_ROOT}/sources/medre-adapter-lxmf}"
	for src in "${MEDRE_CORE_SRC}" "${MEDRE_MATRIX_SRC}" "${MEDRE_MESHTASTIC_SRC}"; do
		if [[ ! -d ${src}/src/medre ]]; then
			die "MEDRE source ${src} does not look like a medre checkout/worktree"
		fi
	done
	# LXMF adapter worktree: consumed READ-ONLY (mounted at /src/lxmf for the
	# runtime shadowing; never modified by the lab).
	if [[ ! -d "${MEDRE_LXMF_SRC}/src/medre/adapters/lxmf" ]]; then
		die "MEDRE_LXMF_SRC=${MEDRE_LXMF_SRC} does not look like the lxmf adapter worktree"
	fi
	echo "medre selected source checkouts (normal profile):"
	echo "  core:       ${MEDRE_CORE_SRC} ($(git -C "${MEDRE_CORE_SRC}" rev-parse --short HEAD))"
	echo "  matrix:     ${MEDRE_MATRIX_SRC} ($(git -C "${MEDRE_MATRIX_SRC}" rev-parse --short HEAD))"
	echo "  meshtastic: ${MEDRE_MESHTASTIC_SRC} ($(git -C "${MEDRE_MESHTASTIC_SRC}" rev-parse --short HEAD))"
	echo "  lxmf:       ${MEDRE_LXMF_SRC} ($(git -C "${MEDRE_LXMF_SRC}" rev-parse --short HEAD)) READ-ONLY"
fi

# --- Bounded health waits ------------------------------------------------------
# Every health wait has an exact total budget: the Docker request itself is
# bounded, and the wait cannot run past the deadline it was given, however
# long the daemon takes to answer.
# The exit status names the outcome: 0 healthy, 2 unhealthy, 3 absent,
# 1 the budget ran out.
wait_healthy_container() {
	local container=$1 limit=$2 deadline state remaining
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
			return 2
			;;
		missing | absent)
			return 3
			;;
		esac
		sleep 5
	done
	return 1
}

# Every health wait reports the same way: the outcome decides the message.
report_health_wait() {
	local container=$1 limit=$2 status=0
	wait_healthy_container "${container}" "${limit}" || status=$?
	case "${status}" in
	0) return 0 ;;
	2) die "${container} became unhealthy" ;;
	3) die "${container} container is absent (crashed?)" ;;
	*) die "${container} did not become healthy within ${limit}s" ;;
	esac
}

openhop_wait_healthy() {
	report_health_wait "$1" "$2"
}

openhop_radio_wait_healthy() {
	report_health_wait "$1" "$2"
}

# --- Single medre-instance enforcement ----------------------------------------
# EVERY up.sh-orchestrated path (plain, --with-medre, --normal) stops BOTH
# modes' medre containers before anything else: both modes run @medre:lab.test
# (one bot account, one api client per node). Plain bring-ups enforce this too
# - a mode switch through the plain path must not leave the other mode's
# medre runtime fighting the relays for room mapping. Compose stop is a no-op
# on absent containers, so this is idempotent. (Raw `docker compose` with both
# profiles active is NOT guarded here - this enforcement is an up.sh
# orchestration guarantee, not a compose-level one.)
rm -f lab/state/last-bringup.json
record_pre_existing_containers
log "Ensuring previous MEDRE owners are DOWN (single-instance rule)"
# The fault rig only ever exists alongside the bridge rig (the fault
# driver starts its MEDRE with BOTH profiles), and the fault services
# depend on openhop-repeater-a, which only the bridge/radio profiles
# enable. Activating the fault profile ALONE asks compose for a model
# it can never validate, so pair the profiles the way the driver does.
# Compose stop starts no dependencies and is a no-op on absent
# containers, so the cleanup semantics are unchanged.
docker compose --profile openhop-bridge --profile openhop-fault stop medre-openhop-fault >/dev/null
docker compose --profile openhop-bridge stop medre-openhop-bridge >/dev/null
docker compose --profile openhop stop medre-openhop openhop-repeater openhop-mesh-c-medre >/dev/null
docker compose --profile openhop-bridge stop openhop-mesh-c-peer >/dev/null
docker compose --profile openhop-bridge --profile openhop-fault stop openhop-fault-proxy >/dev/null
docker compose --profile openhop-radio stop openhop-repeater-a openhop-repeater-b openhop-radio-relay >/dev/null
docker compose --profile websocket stop meshtasticd-ws meshtasticd-ws-peer ws-tls-front >/dev/null
docker compose --profile medre stop medre-relay >/dev/null
docker compose --profile medre stop meshtasticd-a-medre meshtasticd-b-medre >/dev/null
docker compose --profile normal stop medre-normal >/dev/null
docker compose --profile normal stop meshtasticd-c-medre meshtasticd-c-peer >/dev/null

mkdir -p lab/state/config "${LOG_DIR}/scenarios"

if ((DO_RESET)); then
	log "Reset requested: wiping volumes and lab state"
	bash lab/reset.sh
fi

# --- openHop profile (OPT-IN, self-contained) --------------------------------
# The openHop profile is a STANDALONE rig: it needs neither Synapse nor the
# mmrelay relays nor any Matrix room. It is the hardware-free
# MEDRE<->openHop Docker qualifier:
#   openhop-repeater  the openHop repeater (radio_type: null) serving the
#                     MeshCore companion over TCP 5000 on the private
#                     `openhop` compose network (never published);
#   medre-openhop     the MEDRE runtime whose MeshCore adapter talks to
#                     that companion, plus the existing MeshC sim node.
#
# Everything below is gated on WITH_OPENHOP, so a default bring-up stays
# byte-identical to today's 2-relay topology.
if ((WITH_OPENHOP)); then
	COMPOSE=(docker compose --profile openhop)

	# --- Build -------------------------------------------------------------
	if ((! SKIP_BUILD)); then
		log "Building images (openhop repeater + medre openhop)"
		"${COMPOSE[@]}" build --pull openhop-mesh-c-medre
		openhop_build "${COMPOSE[@]}" build openhop-repeater medre-openhop
	else
		log "Skipping image build"
	fi
	python3 lab/openhop_image_pins.py --repeater medre-lab/openhop-repeater:latest \
		--medre medre-lab/medre-openhop-dev:latest

	# --- Generated openHop configs (identities + credentials) -------------
	# Identities and credentials are generated into the GITIGNORED
	# lab/state/ tree and substituted into the committed contract configs.
	# They never enter git, and they persist across bring-ups so the
	# companion keeps the SAME identity across restarts (persistence
	# evidence).
	log "Generating openHop configs into lab/state/config/"
	python3 lab/tools/openhop_config_render.py openhop

	# --- Bring-up ----------------------------------------------------------
	log "Starting the MeshC sim node (meshtasticd-c-medre)"
	"${COMPOSE[@]}" up -d --no-build openhop-mesh-c-medre
	log "Starting the openHop repeater (radio_type: null)"
	"${COMPOSE[@]}" up -d --no-build --force-recreate openhop-repeater
	log "Starting medre-openhop (meshcore adapter -> openhop-repeater:5000)"
	"${COMPOSE[@]}" up -d --no-build --force-recreate medre-openhop

	openhop_wait_healthy medre-lab-openhop-mesh-c-medre 240
	openhop_wait_healthy medre-lab-openhop-repeater 240
	openhop_wait_healthy medre-lab-medre-openhop 240
	python3 lab/openhop_image_pins.py --running --repeater medre-lab-openhop-repeater --medre medre-lab-medre-openhop

	# --- Live source provenance -------------------------------------------
	# Now that the containers are up, the openHop manifest is checked with
	# LIVE container inspection: each pinned source must be mounted
	# read-only at its target and its live import must resolve there.
	if [[ -n ${LAB_SOURCE_MANIFEST_OPENHOP:-} ]]; then
		log "Verifying the live openHop source mounts"
		python3 lab/check_source_mounts.py "${LAB_SOURCE_MANIFEST_OPENHOP}" ||
			die "openHop source provenance check failed"
	fi

	log "Capturing openHop logs"
	docker logs medre-lab-openhop-repeater >"${LOG_DIR}/openhop-repeater-${TS}.log" 2>&1 || true
	docker logs medre-lab-medre-openhop >"${LOG_DIR}/medre-openhop-${TS}.log" 2>&1 || true

	# The openHop family's pins live in the shared "openhop_sources"
	# section; this section describes the Phase 2 rig. Both REPLACE any
	# earlier section of the same name (lab/version_record.py), so the
	# record never carries two openHop sections with different pins.
	python3 lab/openhop_pins.py "${LAB_SOURCE_MANIFEST_OPENHOP}" \
		--record lab/VERSION >/dev/null ||
		die "could not record the openHop pins"
	python3 lab/version_record.py set openhop_profile <<EOF
  source_pins: see the openhop_sources section (the SAME checkouts this rig builds and runs from)
  image_openhop: medre-lab/openhop-repeater:latest (lab/openhop/Dockerfile; local checkouts installed in order: openhop_core, then openhop_repeater)
  image_medre: medre-lab/medre-openhop-dev:latest (lab/medre-openhop/Dockerfile; medre + meshcore + meshtastic at the locked revisions)
  topology: openhop-repeater (radio_type null, companion TCP 5000 on the private medre-lab-openhop network, never published) + medre-openhop
  radio: NONE (hardware-free qualifier; NullRadio raises on send, so no delivery is possible)
EOF

	log "openHop profile is UP"
	cat <<EOF
  openhop-repeater: medre-lab-openhop-repeater (companion TCP 5000, private network only)
  medre-openhop:     medre-lab-medre-openhop (meshcore -> openhop-repeater:5000, meshtastic -> meshtasticd-c-medre)
  MeshC sim node:    medre-lab-openhop-mesh-c-medre
  Logs:              ${LOG_DIR}/openhop-repeater-${TS}.log, ${LOG_DIR}/medre-openhop-${TS}.log
  Lifecycle check:   lab/openhop/lifecycle_check.sh
  Teardown:          lab/down.sh
EOF
	write_last_bringup_record
	exit 0
fi

# --- openHop VIRTUAL RADIO profile (OPT-IN, self-contained) -----------------
# Two openHop repeaters wired to the LAB's virtual radio relay instead of to
# hardware. The RF MEDIUM is simulated; the MeshCore packets that cross it
# are real (encrypted by one repeater, decrypted by the other).
#
# This rig is standalone: the relay holds exactly two client slots (the two
# repeaters' radios) and each companion holds exactly one client, so it can
# never share a rig with another profile.
if ((WITH_OPENHOP_RADIO)); then
	COMPOSE=(docker compose --profile openhop-radio)

	# --- Build -------------------------------------------------------------
	if ((! SKIP_BUILD)); then
		log "Building images (virtual radio relay + openhop repeater + medre openhop)"
		openhop_build "${COMPOSE[@]}" build openhop-radio-relay openhop-repeater-a openhop-repeater-b openhop-radio-probe
	else
		log "Skipping image build"
	fi
	python3 lab/openhop_image_pins.py --repeater medre-lab/openhop-repeater:latest \
		--medre medre-lab/medre-openhop-dev:latest

	# --- Generated repeater configs (identities + credentials) --------------
	# Each repeater gets its OWN companion identity and credentials: the two
	# nodes must never share an identity. Everything is generated into the
	# GITIGNORED lab/state/ tree and substituted into the committed template.
	log "Generating openHop radio configs into lab/state/config/"
	python3 lab/tools/openhop_config_render.py openhop-radio

	# --- Bring-up ----------------------------------------------------------
	log "Starting the virtual radio relay"
	"${COMPOSE[@]}" up -d --no-build openhop-radio-relay
	log "Starting the two openHop repeaters (radio_type: modem_tcp -> the relay)"
	"${COMPOSE[@]}" up -d --no-build --force-recreate openhop-repeater-a openhop-repeater-b

	openhop_radio_wait_healthy medre-lab-openhop-radio-relay 120
	openhop_radio_wait_healthy medre-lab-openhop-repeater-a 240
	openhop_radio_wait_healthy medre-lab-openhop-repeater-b 240
	python3 lab/openhop_image_pins.py --running --repeater medre-lab-openhop-repeater-a --repeater medre-lab-openhop-repeater-b
	python3 lab/check_source_mounts.py "${LAB_SOURCE_MANIFEST_OPENHOP}" --openhop-radio

	log "Capturing openHop radio logs"
	docker logs medre-lab-openhop-radio-relay >"${LOG_DIR}/openhop-radio-relay-${TS}.log" 2>&1 || true
	docker logs medre-lab-openhop-repeater-a >"${LOG_DIR}/openhop-radio-repeater-a-${TS}.log" 2>&1 || true
	docker logs medre-lab-openhop-repeater-b >"${LOG_DIR}/openhop-radio-repeater-b-${TS}.log" 2>&1 || true

	python3 lab/openhop_pins.py "${LAB_SOURCE_MANIFEST_OPENHOP}" \
		--record lab/VERSION >/dev/null ||
		die "could not record the openHop pins"
	python3 lab/version_record.py set openhop_radio_profile <<EOF
  source_pins: see the openhop_sources section (the SAME checkouts this rig builds and runs from)
  image_relay: medre-lab/openhop-radio-relay:latest (lab/openhop-radio/Dockerfile; lab-owned asyncio service speaking the openHop Modem protocol)
  topology: openhop-radio-relay + openhop-repeater-a + openhop-repeater-b on the private medre-lab-openhop-radio network (no host ports)
  radio: VIRTUAL (the lab relay simulates the RF medium; the MeshCore packets crossing it are real)
EOF

	log "openHop virtual radio profile is UP"
	cat <<EOF
  relay:        medre-lab-openhop-radio-relay (openHop Modem protocol, TCP 5055, private network only)
  repeater A:   medre-lab-openhop-repeater-a (companion TCP 5000, private network only)
  repeater B:   medre-lab-openhop-repeater-b (companion TCP 5000, private network only)
  Logs:         ${LOG_DIR}/openhop-radio-*-${TS}.log
  Packet proof: lab/openhop-radio/packet_proof.sh
  Teardown:     lab/down.sh
EOF
	write_last_bringup_record
	exit 0
fi

# --- WebSocket PHONEAPI qualification profile (OPT-IN, standalone) -----------
# A hardware-free rig for the Meshtastic WebSocket PhoneAPI transport
# (mtjk WebSocketInterface): the dedicated meshtasticd-ws node (Webserver
# section enabled; see lab/config/meshtasticd-ws.yaml), its peer node (the
# injection/witness surface on the same sim meshnet), and the lab-CA TLS
# front the wss:// clients verify against. The rig needs no Synapse and no
# relays, and the node's single WebSocket slot belongs to the scenario
# client alone.
#
# The node's PhoneAPI WebSocket route needs firmware containing the
# WebSocket PhoneAPI (meshtastic/firmware PR #12413); on a firmware build
# without the route the services come up and the scenarios SKIP naming
# that requirement, so the rig proves its wiring either way.
if ((WITH_WEBSOCKET)); then
	COMPOSE=(docker compose --profile websocket)

	# --- Build -------------------------------------------------------------
	if ((! SKIP_BUILD)); then
		log "Building images (lab-tools + websocket TLS front + meshtasticd wrapper)"
		"${COMPOSE[@]}" build --pull meshtasticd-ws
		"${COMPOSE[@]}" build lab-tools ws-tls-front
	else
		log "Skipping image build"
	fi

	# --- Certificate material (per installation, gitignored) ---------------
	# Idempotent: existing, unexpired material is reused. Without it the
	# front fails closed and the wss:// scenarios SKIP with the command.
	log "Ensuring the lab WebSocket CA and front certificate exist"
	bash lab/websocket/gen-certs.sh ||
		die "could not generate the WebSocket certificate material (openssl required)"

	# --- Bring-up ----------------------------------------------------------
	log "Starting the WebSocket qualification node pair (sim meshnet)"
	"${COMPOSE[@]}" up -d --no-build meshtasticd-ws meshtasticd-ws-peer
	log "Starting the TLS front (lab CA -> meshtasticd-ws:4404)"
	"${COMPOSE[@]}" up -d --no-build --force-recreate ws-tls-front

	report_health_wait medre-lab-mesh-ws 240
	report_health_wait medre-lab-mesh-ws-peer 240
	report_health_wait medre-lab-ws-tls-front 240

	log "Capturing WebSocket rig logs"
	docker logs medre-lab-mesh-ws >"${LOG_DIR}/meshtasticd-ws-${TS}.log" 2>&1 || true
	docker logs medre-lab-ws-tls-front >"${LOG_DIR}/ws-tls-front-${TS}.log" 2>&1 || true

	MESHTASTICD_REF="$(awk '$1 == "FROM" {print $2; exit}' lab/meshtasticd/Dockerfile)"
	WS_NODE_IMAGE_ID="$(docker inspect --type container --format '{{.Image}}' medre-lab-mesh-ws)"
	WS_PEER_IMAGE_ID="$(docker inspect --type container --format '{{.Image}}' medre-lab-mesh-ws-peer)"
	WS_NODE_FIRMWARE="$(docker exec medre-lab-mesh-ws meshtasticd -V 2>/dev/null | tail -1)"
	WS_PEER_FIRMWARE="$(docker exec medre-lab-mesh-ws-peer meshtasticd -V 2>/dev/null | tail -1)"

	python3 lab/version_record.py set websocket_profile <<EOF
  meshtasticd_declared_base: ${MESHTASTICD_REF}
  meshtasticd_ws_image_id: ${WS_NODE_IMAGE_ID}
  meshtasticd_ws_peer_image_id: ${WS_PEER_IMAGE_ID}
  meshtasticd_ws_firmware: ${WS_NODE_FIRMWARE}
  meshtasticd_ws_peer_firmware: ${WS_PEER_FIRMWARE}
  image_node: medre-lab/meshtasticd-lab:latest (lab/meshtasticd/Dockerfile; config lab/config/meshtasticd-ws.yaml enables the Webserver section: plain PhoneAPI 4404 via HTTPPort/HTTPBindAll, unconsumed TLS 9443)
  image_front: medre-lab/ws-tls-front:latest (lab/websocket/Dockerfile; lab-owned TLS splice, cert material from the gitignored lab/state/websocket tree)
  topology: meshtasticd-ws + meshtasticd-ws-peer + ws-tls-front on the private medre-lab-mesh-ws network (no host ports; one WebSocket client slot, owned by the scenario client)
  client: ws-probe one-shot container (lab-tools image; scenarios/lib/ws_client.py)
EOF

	log "WebSocket qualification profile is UP"
	cat <<EOF
  ws node:        medre-lab-mesh-ws (PhoneAPI plain 4404 inside the network; no host ports)
  ws peer:        medre-lab-mesh-ws-peer (injection/witness surface, no relay)
  TLS front:      medre-lab-ws-tls-front (lab CA; wss:// via ws-tls-front:8443 inside the network)
  Probe:          docker compose --profile websocket run --rm ws-probe python3 /scenarios/lib/ws_client.py --help
  Scenarios:      lab/run-scenarios.sh websocket-roundtrip websocket-4001-reconnect websocket-soak
  Teardown:       lab/down.sh
EOF
	write_last_bringup_record
	exit 0
fi

# --- SESSION COMMUNITIES qualification profile (OPT-IN, standalone) -----------
# A hardware-free rig for the Session Communities server: the pinned PySOGS
# source (sources.lock.json session-pysogs; the reference implementation the
# official Session Communities run and the adapter's qualification
# reference) served by uwsgi on the private session network, with a
# loopback-only host publish for host-side adapter runs. State (db, the
# server key sogs generates itself, uploads) lives on the named volume; the
# seeded interop room is created by the container entrypoint on first
# start. See docs/sogs-qualification.md.
if ((WITH_SESSION)); then
	COMPOSE=(docker compose --profile session)

	# --- Build -------------------------------------------------------------
	if ((! SKIP_BUILD)); then
		log "Building images (PySOGS server wrapper)"
		"${COMPOSE[@]}" build --pull sogs
	else
		log "Skipping image build"
	fi

	# --- Bring-up ----------------------------------------------------------
	log "Starting the SOGS server (seeded interop room, persistent state)"
	"${COMPOSE[@]}" up -d --no-build sogs

	report_health_wait medre-lab-sogs 240

	log "Capturing SOGS rig logs"
	docker logs medre-lab-sogs >"${LOG_DIR}/sogs-${TS}.log" 2>&1 || true

	SOGS_BASE="$(awk '$1 == "FROM" {print $2; exit}' lab/session/Dockerfile)"
	SOGS_IMAGE_ID="$(docker inspect --type container --format '{{.Image}}' medre-lab-sogs)"
	SOGS_REF="$(git -C "${LAB_ROOT}/sources/session-pysogs" rev-parse HEAD)"
	SOGS_DEBS="$(docker exec medre-lab-sogs dpkg-query --show --showformat='${Package}=${Version}\n' python3-sogs python3-session-util python3-oxenmq python3-oxenc uwsgi uwsgi-plugin-python3 2>/dev/null | tr '\n' ' ')"
	SOGS_PUBKEY="$(docker exec medre-lab-sogs python3 -c 'from sogs import crypto; print(crypto.server_pubkey_hex)')"
	LAB_SOGS_PORT="${LAB_SOGS_PORT:-8010}"

	python3 lab/version_record.py set session_profile <<EOF
  pysogs_declared_source: ${LAB_ROOT}/sources/session-pysogs @ ${SOGS_REF} (the sources.lock.json pin)
  sogs_declared_base: ${SOGS_BASE}
  sogs_image_id: ${SOGS_IMAGE_ID}
  sogs_debs: ${SOGS_DEBS}(the floating deb closure: the oxen Session/Oxen bindings plus the uwsgi serving stack; the application code is the pinned checkout)
  topology: sogs on the private medre-lab-session network; host publish 127.0.0.1:${LAB_SOGS_PORT}->3030 (loopback only)
  room: interop (seeded by the container entrypoint on first start)
  client: sogs-probe one-shot container (sogs-lab image; lab/session/probe.py)
EOF

	log "Session Communities qualification profile is UP"
	cat <<EOF
  sogs server:    medre-lab-sogs (uwsgi :3030 inside medre-lab-session)
  host room URL:  http://127.0.0.1:${LAB_SOGS_PORT}/interop?public_key=${SOGS_PUBKEY}
  Probe:          docker compose --profile session run --rm sogs-probe
  Teardown:       lab/down.sh
EOF
	write_last_bringup_record
	exit 0
fi

# --- Build -------------------------------------------------------------------
if ((! SKIP_BUILD)); then
	log "Building images (mmrelay dev + lab-tools + unprivileged synapse/meshtasticd wrappers)"
	"${COMPOSE[@]}" build --pull meshtasticd-a
	"${COMPOSE[@]}" build mmrelay-a mmrelay-b lab-tools synapse telegram-fake discord-fake discord-tls-front simplex-fake
	if ((WITH_MEDRE)); then
		log "Building image (medre dev)"
		"${COMPOSE[@]}" build medre-relay
	fi
	if ((WITH_NORMAL)); then
		log "Building image (medre dev, shared by medre-normal)"
		"${COMPOSE[@]}" build medre-normal
	fi
else
	log "Skipping image build"
fi

# --- Adapter-at-head fakes (telegram + discord + simplexchat) ----------------
# The fake Bot API / REST+gateway doubles serve the adapter-at-head legs
# (sources.lock.json medre-adapter-telegram / medre-adapter-discord /
# medre-adapter-simplexchat; the instance contracts live in
# lab/config/medre-adapter-*.yaml). The discord REST name (discord.com) is
# redirected lab-only through the TLS front, whose certificate material is
# generated per installation (gitignored lab/state/discord-fake/) BEFORE
# the front starts: the front fails closed without it. The simplex fake is
# a LIBRARY, not an endpoint: the compose service publishes the built
# libsimplex.so into gitignored lab/state/simplex-fake/libs (the bind must
# pre-exist: create_host_path is false), where the adapter contract's
# libs_dir / SIMPLEX_LIBS_DIR points. The one-shot redirect probe is never
# started here (compose profile `discord-redirect`).
log "Ensuring the lab discord redirect CA and front certificate exist"
bash lab/fakes/discord/gen-certs.sh ||
	die "could not generate the discord redirect certificate material (openssl required)"
mkdir -p lab/state/simplex-fake/libs
log "Starting the adapter-at-head fakes (telegram Bot API, discord REST+gateway, discord TLS front, simplex native library)"
"${COMPOSE[@]}" up -d --no-build telegram-fake discord-fake simplex-fake
"${COMPOSE[@]}" up -d --no-build --force-recreate discord-tls-front

# --- Generated relay configs -------------------------------------------------
# Contract configs in lab/config/ are copied verbatim into lab/state/config/
# (the bind the relay containers mount). No patching: the committed configs
# are the canonical 2-relay topology. The ONLY patches are profile-gated and
# land in the generated copies only (committed configs stay byte-identical):
#   - trust injection: @medre:lab.test added to trusted_relays (both medre
#     modes; the relays must treat the medre bot's canonical envelopes as
#     trusted peer relay claims, exactly like the other relay bot's).
#   - normal-profile room mapping: under --normal each relay maps ONLY the
#     two shared bridge rooms (ch0/ch2); under the stress/default profiles
#     the four per-meshnet rooms are kept.
#   - medre-profile room mapping: under --with-medre every (mesh, room) pair
#     has EXACTLY ONE bridge (owner ruling 2026-12-20: two bridges posting
#     into the same room from the same mesh is not a supported shape — the
#     room would hold two copies of a message, so a radio tapback produced
#     two competing reaction claims in that room). medre keeps the four
#     per-meshnet rooms (its committed routes); mmrelay-a moves to the two
#     shared bridge rooms on its own Alpha channels; mmrelay-b keeps ONLY the
#     #lab-alpha-ch0 -> Beta ch0 interop leg — the cross-mesh room, where the
#     Alpha-side view is medre's and the Beta-side view is mmrelay-b's. Each
#     bridge also maps at most one room per channel index, so a radio
#     receive is never posted into two rooms (the old dual-room echo). The
#     ring still circulates closed: Beta ch0 -> #lab-alpha-ch0 (relay-b) ->
#     Alpha ch0 (medre TX) -> #lab-alpha-ch0 (medre render, TX-suppressed by
#     its own-echo guard) and Alpha/Beta air -> the owners' rooms; a message
#     can travel both meshes and every return leg is stopped by the bridges'
#     own-node / same-meshnet / self-echo guards. Regress any of those
#     guards and the travelling copy re-enters its origin mesh with a fresh
#     prefix and cycles forever - exactly the loop this wiring keeps
#     observable. The default and --normal paths keep the four-room
#     committed mapping.
log "Generating relay configs into lab/state/config/"
for relay in "${RELAYS[@]}"; do
	cp "lab/config/mmrelay-${relay}.yaml" "lab/state/config/mmrelay-${relay}.yaml"
done

# Normal-profile room mapping (generated copies only): replace the four-room
# matrix_rooms block with the shared bridge surface. relay-b maps ONLY the
# two plaintext bridge rooms. relay-a ALSO maps the persistent encrypted
# stretch room (#lab-bridge-e2ee, channel 0): mapping it on BOTH relays would
# duplicate the radio-origin fanout (the normal-fanout/parity exactly-once
# contract breaks); mapping it on relay-a only leaves one encrypted room
# where the scenario can exercise relay-a's encrypted-room plugin responses
# (megolm m.room.encrypted attachment delivery) against a real rig.
if ((WITH_NORMAL)); then
	log "Restricting mmrelay room mapping to the shared bridge rooms (normal profile; relay-a also maps the e2ee room)"
	python3 - <<'PYROOMS'
import re

PLAINTEXT_BRIDGE_BLOCK = (
    "matrix_rooms:\n"
    '  - id: "#lab-bridge:lab.test"\n'
    "    meshtastic_channel: 0\n"
    '  - id: "#lab-bridge-ch2:lab.test"\n'
    "    meshtastic_channel: 2\n"
)
E2EE_BRIDGE_BLOCK = (
    PLAINTEXT_BRIDGE_BLOCK
    + '  - id: "#lab-bridge-e2ee:lab.test"\n'
    + "    meshtastic_channel: 0\n"
)
pattern = re.compile(
    r"matrix_rooms:\n(?:  - id:.*\n    meshtastic_channel: \d+\n)+"
)
RELAY_BLOCKS = {
    "a": (E2EE_BRIDGE_BLOCK, "#lab-bridge (ch0) + #lab-bridge-ch2 (ch2) + #lab-bridge-e2ee (ch0)"),
    "b": (PLAINTEXT_BRIDGE_BLOCK, "#lab-bridge (ch0) + #lab-bridge-ch2 (ch2)"),
}
for relay, (block, summary) in RELAY_BLOCKS.items():
    path = f"lab/state/config/mmrelay-{relay}.yaml"
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    new_text, count = pattern.subn(block, text)
    if count != 1:
        raise SystemExit(
            f"mmrelay-{relay}: expected exactly one matrix_rooms block, "
            f"matched {count} in {path}"
        )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(new_text)
    print(f"  mmrelay-{relay}: matrix_rooms -> {summary}")
PYROOMS
fi

# Medre-profile room mapping (generated copies only): see the patch summary
# above. relay-a owns the two shared bridge rooms on its own Alpha channels;
# relay-b owns ONLY the alpha-ch0 interop leg (medre keeps the per-meshnet
# rooms, so every (mesh, room) pair has exactly one bridge and every bridge
# maps at most one room per channel index).
if ((WITH_MEDRE)); then
	log "Restricting mmrelay room mapping to one bridge per (mesh, room): relay-a -> the bridge rooms, relay-b -> the alpha-ch0 interop leg (medre profile)"
	python3 - <<'PYROOMS'
import re

ALPHA_BLOCK = (
    "matrix_rooms:\n"
    '  - id: "#lab-bridge:lab.test"\n'
    "    meshtastic_channel: 0\n"
    '  - id: "#lab-bridge-ch2:lab.test"\n'
    "    meshtastic_channel: 2\n"
)
BETA_INTEROP_BLOCK = (
    "matrix_rooms:\n"
    '  - id: "#lab-alpha-ch0:lab.test"\n'
    "    meshtastic_channel: 0\n"
)
pattern = re.compile(
    r"matrix_rooms:\n(?:  - id:.*\n    meshtastic_channel: \d+\n)+"
)
RELAY_BLOCKS = {
    "a": (ALPHA_BLOCK, "#lab-bridge (ch0) + #lab-bridge-ch2 (ch2)"),
    "b": (BETA_INTEROP_BLOCK, "#lab-alpha-ch0 (ch0, interop)"),
}
for relay, (block, summary) in RELAY_BLOCKS.items():
    path = f"lab/state/config/mmrelay-{relay}.yaml"
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    new_text, count = pattern.subn(block, text)
    if count != 1:
        raise SystemExit(
            f"mmrelay-{relay}: expected exactly one matrix_rooms block, "
            f"matched {count} in {path}"
        )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(new_text)
    print(f"  mmrelay-{relay}: matrix_rooms -> {summary}")
PYROOMS
fi

# Trust wiring (both medre modes): the relays must treat the medre bot's
# canonical envelopes as trusted peer relay claims, exactly like the other
# relay bot's. Committed mmrelay configs stay byte-identical; the injected
# MXID lands only in the generated copies the containers mount.
if ((WITH_MEDRE)) || ((WITH_NORMAL)); then
	log "Injecting ${MEDRE_BOT_MXID} into mmrelay trusted_relays (generated configs)"
	for relay in "${RELAYS[@]}"; do
		file="lab/state/config/mmrelay-${relay}.yaml"
		other="@relay-b:lab.test"
		[[ ${relay} == "b" ]] && other="@relay-a:lab.test"
		if grep -q "${MEDRE_BOT_MXID}" "${file}"; then
			echo "  mmrelay-${relay}: ${MEDRE_BOT_MXID} already trusted"
		elif grep -q "trusted_relays: \[\"${other}\"\]" "${file}"; then
			sed -i "s|trusted_relays: \[\"${other}\"\]|trusted_relays: [\"${other}\", \"${MEDRE_BOT_MXID}\"]|" "${file}"
			echo "  mmrelay-${relay}: trusted_relays=[${other}, ${MEDRE_BOT_MXID}]"
		else
			die "mmrelay-${relay}: expected trusted_relays [\"${other}\"] not found in ${file}"
		fi
	done
fi

wait_healthy() {
	local name=$1
	local timeout=${2:-240}
	report_health_wait "${name}" "${timeout}"
}

# require_config_fresh CONTAINER CONFIG
#   Generation-consistency gate: the running container's StartedAt must
#   POSTDATE its generated config's mtime. Closes the aborted-bring-up
#   mixed-generation window (config regenerated, bridge never restarted)
#   that ran a fanout pass against relays still mapping the OLD rooms
#   (triage 2026-11-11). StartedAt parsing per the scenario suite's
#   generation-bounded queue snapshots (RFC3339 truncated to whole UTC
#   seconds vs the config mtime's epoch seconds; up.sh writes configs well
#   before starting the containers, so second granularity is unambiguous).
require_config_fresh() {
	local container=$1 config=$2
	local started config_epoch started_epoch
	started="$(docker inspect --format '{{.State.StartedAt}}' "${container}" 2>/dev/null | cut -c1-19 | tr 'T' ' ')"
	[[ -n ${started} ]] || die "generation gate: cannot read StartedAt of ${container} (is it running?)"
	[[ -f ${config} ]] || die "generation gate: generated config missing: ${config}"
	config_epoch="$(stat -c %Y "${config}")"
	started_epoch="$(date -u -d "${started}" +%s)"
	if ((started_epoch > config_epoch)); then
		echo "  ${container}: started $(date -u -d "${started}" '+%H:%M:%SZ') postdates ${config} (generation consistent)"
	else
		die "${container} (started ${started}Z) does NOT postdate its generated config ${config} (mtime $(date -u -d "@${config_epoch}" '+%Y-%m-%dT%H:%M:%SZ')) - mixed generation: the process may run stale room mapping against regenerated state; rerun lab/up.sh to regenerate and restart"
	fi
}

# --- Synapse -------------------------------------------------------------------
log "Synapse: generating config if needed"
if ! "${COMPOSE[@]}" run --rm --entrypoint sh synapse -c 'test -f /data/homeserver.yaml' >/dev/null 2>&1; then
	"${COMPOSE[@]}" run --rm synapse generate
	echo "  generated homeserver.yaml"
fi
log "Synapse: applying lab overrides (idempotent, version-aware)"
OVERRIDES_OUT="$("${COMPOSE[@]}" run --rm --entrypoint sh \
	--volume "${PWD}/lab/config/synapse-overrides.yaml:/overrides.yaml:ro" \
	--volume "${PWD}/lab/tools/apply-synapse-overrides.sh:/apply-overrides.sh:ro" \
	synapse /apply-overrides.sh /data/homeserver.yaml /overrides.yaml)"
echo "  ${OVERRIDES_OUT:-overrides unchanged}"
if grep -q "reapplied" <<<"${OVERRIDES_OUT}"; then
	log "Synapse: recreating container to load new overrides"
	"${COMPOSE[@]}" up -d --no-build --force-recreate synapse
fi

log "Starting synapse"
"${COMPOSE[@]}" up -d --no-build synapse
wait_healthy "${SYNAPSE_CONTAINER}" 240

# --- Provisioning ---------------------------------------------------------------
log "Starting lab-tools (long-running utility container)"
"${COMPOSE[@]}" up -d --no-build lab-tools

log "Provisioning users and rooms"
if ((WITH_NORMAL)); then
	# Registers @medre:lab.test and creates/joins the two shared bridge
	# rooms (both gated inside provision.py; without the flags nothing
	# changes vs the contract provisioning).
	"${COMPOSE[@]}" run --rm -e LAB_MEDRE_PROFILE=1 -e LAB_NORMAL_PROFILE=1 lab-tools python /opt/lab-tools/provision.py
elif ((WITH_MEDRE)); then
	# Registers @medre:lab.test and joins it to the four bridged rooms
	# (gated inside provision.py; without the flag nothing changes).
	"${COMPOSE[@]}" run --rm -e LAB_MEDRE_PROFILE=1 lab-tools python /opt/lab-tools/provision.py
else
	"${COMPOSE[@]}" run --rm lab-tools python /opt/lab-tools/provision.py
fi

# --- Relay auth (cross-signing chain publication) ---------------------------------
log "Relay bot auth (mmrelay auth login; skipped when credentials exist)"
for relay in "${RELAYS[@]}"; do
	if "${COMPOSE[@]}" run --rm mmrelay-"${relay}" \
		sh -c 'test -f /data/matrix/credentials.json' >/dev/null 2>&1; then
		echo "  mmrelay-${relay}: credentials present, skipping auth login"
	else
		"${COMPOSE[@]}" run --rm mmrelay-"${relay}" \
			python -m mmrelay.cli --config "/config/mmrelay-${relay}.yaml" --home /data \
			auth login \
			--homeserver "http://synapse:8008" \
			--username "@relay-${relay}:lab.test" \
			--password "lab-relay-${relay}-pass"
		echo "  mmrelay-${relay}: auth login complete"
	fi
done

log "Verifying bot self-cross-signing chains"
"${COMPOSE[@]}" run --rm lab-tools \
	python /opt/lab-tools/crosssign_check.py "${#RELAYS[@]}"

# --- Generated medre config (profile only) -------------------------------------
# lab/config/medre-relay.yaml is the committed contract template. The
# generated copy (the bind the medre-relay container mounts) substitutes the
# bot access token and provisioned room IDs from lab/state/runtime.json.
if ((WITH_MEDRE)); then
	log "Generating medre relay config into lab/state/config/medre-relay.yaml"
	MEDRE_BOT_TOKEN="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["users"]["medre"]["access_token"])')"
	R_ALPHA_CH0="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["rooms"]["lab-alpha-ch0"]["room_id"])')"
	R_ALPHA_CH2="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["rooms"]["lab-alpha-ch2"]["room_id"])')"
	R_BETA_CH0="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["rooms"]["lab-beta-ch0"]["room_id"])')"
	R_BETA_CH2="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["rooms"]["lab-beta-ch2"]["room_id"])')"
	python3 - "${MEDRE_BOT_TOKEN}" "${R_ALPHA_CH0}" "${R_ALPHA_CH2}" "${R_BETA_CH0}" "${R_BETA_CH2}" <<'PYGEN'
import sys

token, r_a0, r_a2, r_b0, r_b2 = sys.argv[1:6]
with open("lab/config/medre-relay.yaml", encoding="utf-8") as handle:
    text = handle.read()
for placeholder, value in (
    ("__MEDRE_ACCESS_TOKEN__", token),
    ("__ROOM_ALPHA_CH0__", r_a0),
    ("__ROOM_ALPHA_CH2__", r_a2),
    ("__ROOM_BETA_CH0__", r_b0),
    ("__ROOM_BETA_CH2__", r_b2),
):
    text = text.replace(placeholder, value)
for placeholder in (
    "__MEDRE_ACCESS_TOKEN__",
    "__ROOM_ALPHA_CH0__",
    "__ROOM_ALPHA_CH2__",
    "__ROOM_BETA_CH0__",
    "__ROOM_BETA_CH2__",
):
    if placeholder in text:
        raise SystemExit(f"unsubstituted placeholder remains in medre config: {placeholder}")
with open("lab/state/config/medre-relay.yaml", "w", encoding="utf-8") as handle:
    handle.write(text)
print("  medre-relay.yaml generated (token + room IDs substituted)")
PYGEN
fi

# --- LXMF counterpart bootstrap (normal profile) --------------------------------
# Seeds the host-side LXMF material under lab/state/lxmf/ (gitignored):
#   peer.identity                 persistent counterpart identity (created
#                                 once; its delivery-destination hash is what
#                                 the medre route config addresses)
#   reticulum/config              medre-normal's loopback RNS config
#   reticulum-peer/config         the counterpart's loopback RNS config
# The bootstrap runs INSIDE the medre-normal image (it bakes the pinned RNS)
# with --no-deps so no rig service is started as a side effect.
if ((WITH_NORMAL)); then
	log "Seeding LXMF loopback material into lab/state/lxmf/"
	mkdir -p lab/state/lxmf/reticulum lab/state/lxmf/reticulum-peer
	cp lab/config/reticulum/medre.config lab/state/lxmf/reticulum/config
	cp lab/config/reticulum/peer.config lab/state/lxmf/reticulum-peer/config
	# Seed medre's embedded Reticulum config into the state volume (idempotent;
	# only the config file is replaced, the RNS destination cache survives).
	# Must happen before medre-normal starts: an empty config dir makes RNS
	# write its DEFAULT config, silently dropping the loopback interface.
	"${COMPOSE[@]}" run --rm --no-deps medre-normal \
		sh -c 'mkdir -p /data/reticulum && cp /config-reticulum/medre.config /data/reticulum/config'
	echo "  /data/reticulum/config seeded (loopback UDPInterface 4242<->4243)"
	BOOTSTRAP_OUT="$("${COMPOSE[@]}" run --rm --no-deps medre-normal \
		python /opt/lab-tools/lxmf_peer_bootstrap.py /data-lxmf/peer.identity)"
	echo "${BOOTSTRAP_OUT}" | grep -q "LXMF_PEER_BOOTSTRAP_RESULT=" ||
		die "lxmf peer bootstrap failed: ${BOOTSTRAP_OUT}"
	LXMF_PEER_HASH="$(echo "${BOOTSTRAP_OUT}" | sed -n 's/.*LXMF_PEER_BOOTSTRAP_RESULT=//p' | python3 -c 'import json,sys;print(json.load(sys.stdin)["destination_hash"])')"
	if [[ ${#LXMF_PEER_HASH} -ne 32 ]]; then
		die "lxmf peer destination hash malformed: '${LXMF_PEER_HASH}'"
	fi
	echo "  lxmf peer identity ready; delivery destination hash: ${LXMF_PEER_HASH}"
fi

# --- Generated medre-normal config (normal profile only) ------------------------
# lab/config/medre-normal.yaml is the committed contract template. The
# generated copy substitutes the bot access token, the two shared bridge room
# IDs, and the LXMF counterpart destination hash.
if ((WITH_NORMAL)); then
	log "Generating medre-normal config into lab/state/config/medre-normal.yaml"
	MEDRE_BOT_TOKEN="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["users"]["medre"]["access_token"])')"
	R_BRIDGE="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["rooms"]["lab-bridge"]["room_id"])')"
	R_BRIDGE_CH2="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["rooms"]["lab-bridge-ch2"]["room_id"])')"
	python3 - "${MEDRE_BOT_TOKEN}" "${R_BRIDGE}" "${R_BRIDGE_CH2}" "${LXMF_PEER_HASH}" <<'PYGEN'
import sys

token, r_bridge, r_bridge_ch2, peer_hash = sys.argv[1:5]
with open("lab/config/medre-normal.yaml", encoding="utf-8") as handle:
    text = handle.read()
for placeholder, value in (
    ("__MEDRE_ACCESS_TOKEN__", token),
    ("__ROOM_BRIDGE__", r_bridge),
    ("__ROOM_BRIDGE_CH2__", r_bridge_ch2),
    ("__LXMF_PEER_DEST__", peer_hash),
):
    text = text.replace(placeholder, value)
for placeholder in (
    "__MEDRE_ACCESS_TOKEN__",
    "__ROOM_BRIDGE__",
    "__ROOM_BRIDGE_CH2__",
    "__LXMF_PEER_DEST__",
):
    if placeholder in text:
        raise SystemExit(f"unsubstituted placeholder remains in medre-normal config: {placeholder}")
with open("lab/state/config/medre-normal.yaml", "w", encoding="utf-8") as handle:
    handle.write(text)
print("  medre-normal.yaml generated (token + bridge rooms + lxmf peer hash substituted)")
PYGEN
fi

# --- meshtasticd node pairs ---------------------------------------------------------
log "Starting meshtasticd nodes"
NODES=(meshtasticd-a meshtasticd-a-peer meshtasticd-b meshtasticd-b-peer)
if ((WITH_MEDRE)); then
	# Dedicated medre nodes (compose profile `medre`): meshtasticd-a-medre on
	# AlphaLab, meshtasticd-b-medre on BetaLab. Owned exclusively by
	# medre-relay once it starts (one API client per node).
	NODES+=("${MEDRE_NODES[@]}")
fi
if ((WITH_NORMAL)); then
	# Normal-profile MeshC pair (compose profile `normal`): meshtasticd-c-medre
	# is owned exclusively by medre-normal once it starts; the peer node is the
	# tooling injection/witness surface.
	NODES+=("${NORMAL_NODES[@]}")
fi
"${COMPOSE[@]}" up -d --no-build "${NODES[@]}"
for node in "${NODES[@]}"; do
	wait_healthy "medre-lab-mesh-${node#meshtasticd-}" 240
done

# Channel writes need the nodes' API exclusively: a reconnecting relay force-
# closes the CLI's admin-session handshake mid-flight. On re-runs the relays
# (and the medre relays) may already be up, so stop them for the channel phase.
"${COMPOSE[@]}" stop mmrelay-a mmrelay-b >/dev/null 2>&1 || true
if ((WITH_MEDRE)); then
	"${COMPOSE[@]}" stop medre-relay >/dev/null 2>&1 || true
fi
if ((WITH_NORMAL)); then
	# medre-normal owns meshtasticd-c-medre's only API client slot.
	"${COMPOSE[@]}" stop medre-normal >/dev/null 2>&1 || true
fi

# shellcheck disable=SC1091
source lab/config/meshnet.env

configure_channel() {
	local host=$1 ch_index=$2 key=$3 value=$4
	local attempt
	for attempt in 1 2 3; do
		if docker compose exec -T lab-tools \
			python -m meshtastic --timeout 25 --host "${host}" --ch-set "${key}" "${value}" --ch-index "${ch_index}" >/dev/null 2>&1; then
			return 0
		fi
		echo "  [retry ${attempt}] ch-set ${key} on ${host} idx ${ch_index} failed"
		sleep 5
	done
	die "channel configuration failed for ${host} (index ${ch_index}, ${key})"
}

log "Configuring mesh channels on the meshnet members (primary idx 0 + secondary idx 2)"
CHANNEL_ENTRIES=(
	"meshtasticd-a ${MESH_A_PRIMARY_NAME} ${MESH_A_PRIMARY_PSK} ${MESH_A_SECONDARY_INDEX} ${MESH_A_SECONDARY_NAME} ${MESH_A_SECONDARY_PSK}"
	"meshtasticd-a-peer ${MESH_A_PRIMARY_NAME} ${MESH_A_PRIMARY_PSK} ${MESH_A_SECONDARY_INDEX} ${MESH_A_SECONDARY_NAME} ${MESH_A_SECONDARY_PSK}"
	"meshtasticd-b ${MESH_B_PRIMARY_NAME} ${MESH_B_PRIMARY_PSK} ${MESH_B_SECONDARY_INDEX} ${MESH_B_SECONDARY_NAME} ${MESH_B_SECONDARY_PSK}"
	"meshtasticd-b-peer ${MESH_B_PRIMARY_NAME} ${MESH_B_PRIMARY_PSK} ${MESH_B_SECONDARY_INDEX} ${MESH_B_SECONDARY_NAME} ${MESH_B_SECONDARY_PSK}"
)
if ((WITH_MEDRE)); then
	# The medre nodes share their meshnet's channel identity (same names and
	# PSKs) so they mesh over the simulated air with the existing pair.
	CHANNEL_ENTRIES+=(
		"meshtasticd-a-medre ${MESH_A_PRIMARY_NAME} ${MESH_A_PRIMARY_PSK} ${MESH_A_SECONDARY_INDEX} ${MESH_A_SECONDARY_NAME} ${MESH_A_SECONDARY_PSK}"
		"meshtasticd-b-medre ${MESH_B_PRIMARY_NAME} ${MESH_B_PRIMARY_PSK} ${MESH_B_SECONDARY_INDEX} ${MESH_B_SECONDARY_NAME} ${MESH_B_SECONDARY_PSK}"
	)
fi
if ((WITH_NORMAL)); then
	# MeshC/GammaLab (medre-normal's OWN meshnet): LabPrimC/LabSecC, distinct
	# PSKs from every other meshnet (lab/config/meshnet.env).
	CHANNEL_ENTRIES+=(
		"meshtasticd-c-medre ${MESH_C_PRIMARY_NAME} ${MESH_C_PRIMARY_PSK} ${MESH_C_SECONDARY_INDEX} ${MESH_C_SECONDARY_NAME} ${MESH_C_SECONDARY_PSK}"
		"meshtasticd-c-peer ${MESH_C_PRIMARY_NAME} ${MESH_C_PRIMARY_PSK} ${MESH_C_SECONDARY_INDEX} ${MESH_C_SECONDARY_NAME} ${MESH_C_SECONDARY_PSK}"
	)
fi
for entry in "${CHANNEL_ENTRIES[@]}"; do
	# shellcheck disable=SC2086
	read -r host prim_name prim_psk sec_idx sec_name sec_psk <<<"${entry}"
	# Firmware 2.8.x strips position payloads (and refuses periodic position
	# broadcasts) when the channel's position_precision is 0, the proto default.
	# Lab channels use private PSKs, so full precision (32) is permitted.
	configure_channel "${host}" 0 name "${prim_name}"
	configure_channel "${host}" 0 psk "${prim_psk}"
	configure_channel "${host}" 0 module_settings.position_precision 32
	configure_channel "${host}" "${sec_idx}" name "${sec_name}"
	configure_channel "${host}" "${sec_idx}" psk "${sec_psk}"
	configure_channel "${host}" "${sec_idx}" module_settings.position_precision 32
	echo "  ${host}: primary=${prim_name} secondary[${sec_idx}]=${sec_name}"
done
# Re-check readiness after channel writes (CI-lifted wait-after-config pattern)
for node in "${NODES[@]}"; do
	wait_healthy "medre-lab-mesh-${node#meshtasticd-}" 240
done

log "Snapshotting node identities + over-air mesh visibility"
if ((WITH_MEDRE)); then
	# Includes the medre nodes as third meshnet members (script gates the
	# NODE_PEERS map on the same env var). Runs before any relay/medre
	# container starts, so node API exclusivity holds.
	"${COMPOSE[@]}" run --rm -e LAB_MEDRE_PROFILE=1 lab-tools python /opt/lab-tools/mesh_snapshot.py
elif ((WITH_NORMAL)); then
	# Includes the MeshC pair (script gates on LAB_NORMAL_PROFILE). Runs
	# before medre-normal starts, so the c-medre node's API is still free.
	"${COMPOSE[@]}" run --rm -e LAB_NORMAL_PROFILE=1 lab-tools python /opt/lab-tools/mesh_snapshot.py
else
	"${COMPOSE[@]}" run --rm lab-tools python /opt/lab-tools/mesh_snapshot.py
fi

# --- Relays -------------------------------------------------------------------------
log "Starting MMRelay instances"
RELAY_SERVICES=()
for relay in "${RELAYS[@]}"; do
	RELAY_SERVICES+=("mmrelay-${relay}")
done
"${COMPOSE[@]}" up -d --no-build "${RELAY_SERVICES[@]}"
for relay in "${RELAYS[@]}"; do
	wait_healthy "medre-lab-mmrelay-${relay}" 240
done
# The mmrelay ready file is written only after the Matrix sync loop is running
# (see mmrelay main.py), so healthy == synced Matrix session.

# --- MEDRE relay ---------------------------------------------------------------------
if ((WITH_MEDRE)); then
	log "Starting medre relay (matrix + radio-a + radio-b in one runtime)"
	"${COMPOSE[@]}" up -d --no-build medre-relay
	wait_healthy "medre-lab-medre-relay" 240
	log "Verifying medre bot joined the four bridged rooms"
	"${COMPOSE[@]}" run --rm \
		-e "ROOM_KEYS=lab-alpha-ch0 lab-alpha-ch2 lab-beta-ch0 lab-beta-ch2" \
		lab-tools python - <<'PYJOIN'
import os
import sys
import time

from lab_lib import load_runtime, matrix_request

runtime = load_runtime()
admin_token = runtime["users"]["admin"]["access_token"]
bot = runtime["users"]["medre"]["user_id"]
rooms = [
    (key, runtime["rooms"][key]["room_id"])
    for key in os.environ["ROOM_KEYS"].split()
]
deadline = 60
joined_all = False

while deadline > 0:
    joined_all = True
    for alias, room_id in rooms:
        quoted = room_id.replace("!", "%21").replace(":", "%3A")
        response = matrix_request(
            "GET", f"/_matrix/client/v3/rooms/{quoted}/joined_members", admin_token
        )
        members = (
            response.json().get("joined", {}) if response.status_code == 200 else {}
        )
        if bot not in members:
            joined_all = False
            print(f"  {alias}: {bot} not joined yet")
    if joined_all:
        break
    time.sleep(3)
    deadline -= 3
if not joined_all:
    print(f"MEDRE JOIN FAIL: {bot} did not join all mapped rooms")
    sys.exit(1)
print(f"  {bot} joined all mapped rooms: {', '.join(alias for alias, _ in rooms)}")
PYJOIN
fi

# --- MEDRE normal relay -------------------------------------------------------------
if ((WITH_NORMAL)); then
	log "Starting medre-normal (matrix + radio-c + lxmf loopback in one runtime)"
	"${COMPOSE[@]}" up -d --no-build medre-normal
	wait_healthy "medre-lab-medre-normal" 240
	log "Verifying medre bot joined the shared bridge rooms"
	"${COMPOSE[@]}" run --rm \
		-e "ROOM_KEYS=lab-bridge lab-bridge-ch2" \
		lab-tools python - <<'PYJOIN'
import os
import sys
import time

from lab_lib import load_runtime, matrix_request

runtime = load_runtime()
admin_token = runtime["users"]["admin"]["access_token"]
bot = runtime["users"]["medre"]["user_id"]
rooms = [
    (key, runtime["rooms"][key]["room_id"])
    for key in os.environ["ROOM_KEYS"].split()
]
deadline = 60
joined_all = False

while deadline > 0:
    joined_all = True
    for alias, room_id in rooms:
        quoted = room_id.replace("!", "%21").replace(":", "%3A")
        response = matrix_request(
            "GET", f"/_matrix/client/v3/rooms/{quoted}/joined_members", admin_token
        )
        members = (
            response.json().get("joined", {}) if response.status_code == 200 else {}
        )
        if bot not in members:
            joined_all = False
            print(f"  {alias}: {bot} not joined yet")
    if joined_all:
        break
    time.sleep(3)
    deadline -= 3
if not joined_all:
    print(f"MEDRE JOIN FAIL: {bot} did not join all mapped rooms")
    sys.exit(1)
print(f"  {bot} joined all mapped rooms: {', '.join(alias for alias, _ in rooms)}")
PYJOIN
fi

# --- Scenario env (contract interface for the scenario layer) ------------------------
log "Publishing lab/state/scenario.env"
UNTRUSTED_TOKEN="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["users"]["untrusted"]["access_token"])')"
ALICE_TOKEN="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["users"]["alice"]["access_token"])')"
BOB_TOKEN="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["users"]["bob"]["access_token"])')"
cat >lab/state/scenario.env <<EOF
# Written by lab/up.sh at bring-up. Sourced AFTER scenarios/config.env;
# overrides the contract defaults. Tokens rotate on every provision run.
ROOM_ALPHA_CH0_ALIAS="#lab-alpha-ch0:lab.test"
ROOM_ALPHA_CH2_ALIAS="#lab-alpha-ch2:lab.test"
ROOM_BETA_CH0_ALIAS="#lab-beta-ch0:lab.test"
ROOM_BETA_CH2_ALIAS="#lab-beta-ch2:lab.test"
# Single-bridge-era compat: smoke path is Alpha ch0.
ROOM_BRIDGE_ALIAS="\${ROOM_ALPHA_CH0_ALIAS}"
ROOM_CH2_ALIAS="\${ROOM_ALPHA_CH2_ALIAS}"
ROOM_OTHER_ALIAS="#lab-other:lab.test"
UNTRUSTED_TOKEN="${UNTRUSTED_TOKEN}"
ALICE_TOKEN="${ALICE_TOKEN}"
BOB_TOKEN="${BOB_TOKEN}"
MAP_DB_A="/state/mmrelay-a/database/meshtastic.sqlite"
MAP_DB_B="/state/mmrelay-b/database/meshtastic.sqlite"
PLUGIN_OBS_A="/lab-logs/scenarios/echo-observed-a.jsonl"
PLUGIN_OBS_B="/lab-logs/scenarios/echo-observed-b.jsonl"
# Threenode profile is parked by owner directive; no relay-C surfaces.
PLUGIN_OBS_C=""
# NOTE: radio injection must go through the PEER nodes (meshtasticd-a-peer /
# meshtasticd-b-peer). The relay-connected primary nodes force-close their
# previous TCP API client on every new connection.
NODE_A_INJECT_HOST="meshtasticd-a-peer"
NODE_B_INJECT_HOST="meshtasticd-b-peer"
NODE_A_WITNESS_HOST="meshtasticd-a-peer"
NODE_B_WITNESS_HOST="meshtasticd-b-peer"
EOF
if ((WITH_MEDRE)); then
	MEDRE_TOKEN="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["users"]["medre"]["access_token"])')"
	cat >>lab/state/scenario.env <<EOF
# --- MEDRE bridge profile (written only on --with-medre bring-ups) ---------
MEDRE_BOT_MXID="\${MEDRE_BOT_MXID:-${MEDRE_BOT_MXID}}"
MEDRE_BOT_TOKEN="${MEDRE_TOKEN}"
MEDRE_MAP_DB="/state/medre/state/medre.sqlite"
# Dedicated medre-owned nodes (relay-connected primaries: NEVER inject or
# listen through these; use the peer hosts above).
NODE_A_MEDRE_HOST="meshtasticd-a-medre"
NODE_B_MEDRE_HOST="meshtasticd-b-medre"
EOF
fi
if ((WITH_NORMAL)); then
	MEDRE_TOKEN="$(python3 -c 'import json;print(json.load(open("lab/state/runtime.json"))["users"]["medre"]["access_token"])')"
	cat >>lab/state/scenario.env <<EOF
# --- NORMAL profile (written only on --normal bring-ups) -------------------
# The shared surface is the bridge room pair; the per-meshnet rooms above
# are mapped NOWHERE by the relays in this mode.
MEDRE_BOT_MXID="\${MEDRE_BOT_MXID:-${MEDRE_BOT_MXID}}"
MEDRE_BOT_TOKEN="${MEDRE_TOKEN}"
MEDRE_NORMAL_MAP_DB="/state/medre-normal/state/medre.sqlite"
MEDRE_NORMAL_ROOM_BRIDGE_ALIAS="#lab-bridge:lab.test"
MEDRE_NORMAL_ROOM_BRIDGE_CH2_ALIAS="#lab-bridge-ch2:lab.test"
ROOM_BRIDGE_CH0_ALIAS="#lab-bridge:lab.test"
ROOM_BRIDGE_CH2_ALIAS="#lab-bridge-ch2:lab.test"
# Persistent encrypted stretch room: mapped by relay-a ONLY (generated
# config), so the attachment scenario can drive encrypted-room commands.
ROOM_BRIDGE_E2EE_ALIAS="#lab-bridge-e2ee:lab.test"
# The lxmf0 loopback adapter is part of the normal contract's medre-normal
# runtime, so it is ALWAYS live in this mode: publish the declaration the
# scenario suite keys its conditional lxmf leg on (regenerated on every
# --normal bring-up, so the leg is not silently dropped after a rebuild).
MEDRE_NORMAL_LXMF="1"
# MeshC = GammaLab = meshtasticd-c-medre (medre-normal-owned primary: NEVER
# inject or listen through it) + meshtasticd-c-peer (tooling surface).
NODE_C_INJECT_HOST="meshtasticd-c-peer"
NODE_C_WITNESS_HOST="meshtasticd-c-peer"
NODE_C_MEDRE_HOST="meshtasticd-c-medre"
# LXMF loopback leg: counterpart driver runs INSIDE medre-normal
#   docker compose --profile normal exec -T medre-normal \\
#     python /opt/lab-tools/lxmf_counterpart.py --identity /data-lxmf/peer.identity \\
#       --reticulum-config /data-lxmf/reticulum-peer --storage /data-lxmf/peer-router ...
LXMF_PEER_IDENTITY="/data-lxmf/peer.identity"
LXMF_PEER_DESTINATION_HASH="${LXMF_PEER_HASH}"
LXMF_COUNTERPART_LOG="/lab-logs/lxmf-counterpart-$(date +%Y%m%d-%H%M%S).log"
EOF
fi
echo "  lab/state/scenario.env written"

# --- Smoke ----------------------------------------------------------------------------
if ((! SKIP_SMOKE)); then
	if ((WITH_NORMAL)); then
		# The base 2-relay smoke exercises the four per-meshnet room mapping,
		# which the normal profile deliberately maps NOWHERE — the normal
		# contract has its own smoke instead.
		log "Generation-consistency gate (bridge containers must postdate their generated configs)"
		require_config_fresh medre-lab-mmrelay-a lab/state/config/mmrelay-a.yaml
		require_config_fresh medre-lab-mmrelay-b lab/state/config/mmrelay-b.yaml
		require_config_fresh medre-lab-medre-normal lab/state/config/medre-normal.yaml
		log "Running normal-profile smoke (fan-out x3 meshes, loop-freedom settle, radio->room)"
		"${COMPOSE[@]}" exec -T lab-tools python /opt/lab-tools/normal_smoke.py
		log "LXMF counterpart exchange (loopback Reticulum leg, inside medre-normal)"
		LXMF_LOG="${LOG_DIR}/lxmf-counterpart-${TS}.log"
		LXMF_RX_MARKER="LXMF_RX_${TS}"
		LXMF_TX_MARKER="LXMF_TX_${TS}"
		"${COMPOSE[@]}" exec -T medre-normal python /opt/lab-tools/lxmf_counterpart.py \
			--identity /data-lxmf/peer.identity \
			--reticulum-config /data-lxmf/reticulum-peer \
			--storage /data-lxmf/peer-router \
			--display-name lab-counterpart \
			--expect-text "${LXMF_RX_MARKER}" \
			--send-text "${LXMF_TX_MARKER}" \
			--timeout 240 >"${LXMF_LOG}" 2>&1 &
		LXMF_PID=$!
		LXMF_READY=0
		for _attempt in $(seq 1 30); do
			if grep -q "LXMF_COUNTERPART_READY=" "${LXMF_LOG}" 2>/dev/null; then
				LXMF_READY=1
				break
			fi
			if ! kill -0 "${LXMF_PID}" 2>/dev/null; then
				break
			fi
			sleep 2
		done
		if ((LXMF_READY)); then
			# Room -> LXMF leg: the counterpart must receive a copy of a human
			# text sent into #lab-bridge while it is armed.
			# Stamp-enforcing Reticulum defers the counterpart's announce
			# emission until its proof-of-work stamp is persisted; gate the
			# first marker on that observable with a bounded grace window and
			# proceed regardless, letting the configured lxmf-bridge retries
			# absorb late stamps.
			ARMED_WAIT=0
			for _attempt in $(seq 1 30); do
				if grep -q "LXMF_COUNTERPART_ARMED=" "${LXMF_LOG}" 2>/dev/null; then
					ARMED_WAIT=1
					break
				fi
				if ! kill -0 "${LXMF_PID}" 2>/dev/null; then
					break
				fi
				sleep 2
			done
			if ((ARMED_WAIT)); then
				log "LXMF counterpart announce stamped (armed)"
			else
				log "LXMF counterpart stamp not observed in grace window; proceeding on retries"
			fi
			"${COMPOSE[@]}" exec -T lab-tools python - "${LXMF_RX_MARKER}" <<'PYLXMFSEND'
import sys
import time

from lab_lib import load_runtime, matrix_request

marker = sys.argv[1]
runtime = load_runtime()
token = runtime["users"]["alice"]["access_token"]
room = runtime["rooms"]["lab-bridge"]["room_id"]
response = matrix_request(
    "PUT",
    f"/_matrix/client/v3/rooms/{room}/send/m.room.message/{int(time.time() * 1000)}",
    token,
    {"msgtype": "m.text", "body": marker},
)
if response.status_code >= 400:
    raise SystemExit(f"alice send failed: {response.status_code} {response.text}")
print(f"  alice sent {marker} into #lab-bridge")
PYLXMFSEND
			LXMF_RC=0
			wait "${LXMF_PID}" || LXMF_RC=$?
			RESULT_LINE="$(sed -n 's/.*LXMF_COUNTERPART_RESULT=//p' "${LXMF_LOG}" | tail -1)"
			if [[ -z ${RESULT_LINE} ]]; then
				die "lxmf counterpart produced no RESULT line (rc=${LXMF_RC}); log: ${LXMF_LOG}"
			fi
			export LXMF_RC LXMF_RX_MARKER LXMF_TX_MARKER LXMF_LOG RESULT_LINE
			python3 - <<'PYLXMFCHECK'
import json
import os
import sys
import tempfile

result = json.loads(os.environ["RESULT_LINE"])
problems = []
if not result.get("medre_announce_seen"):
    problems.append("no medre announce seen")
if not any(
    os.environ["LXMF_RX_MARKER"] in str(message.get("content", ""))
    for message in result.get("received", [])
):
    problems.append(f"expected inbound {os.environ['LXMF_RX_MARKER']} not received")
if not result.get("sent_delivered"):
    problems.append("counterpart -> medre delivery not confirmed")
if problems:
    print("LXMF COUNTERPART FAIL:", "; ".join(problems))
    print(json.dumps(result, indent=2))
    sys.exit(1)
print(
    "  counterpart received the room fan-out copy (matrix -> medre lxmf0 -> "
    "counterpart) and its own send was DELIVERED to medre"
)
PYLXMFCHECK
			# LXMF -> room leg: medre must surface the counterpart's message in
			# #lab-bridge as a canonical @medre event.
			"${COMPOSE[@]}" exec -T lab-tools python - "${LXMF_TX_MARKER}" <<'PYLXMFROOM'
import json
import sys
import time

from lab_lib import load_runtime, matrix_request

marker = sys.argv[1]
runtime = load_runtime()
admin_token = runtime["users"]["admin"]["access_token"]
medre_user = runtime["users"]["medre"]["user_id"]
room_id = runtime["rooms"]["lab-bridge"]["room_id"]
deadline = time.monotonic() + 120
found = None
while time.monotonic() < deadline:
    quoted = room_id.replace("!", "%21").replace(":", "%3A")
    response = matrix_request(
        "GET",
        f"/_matrix/client/v3/rooms/{quoted}/messages",
        admin_token,
        params={"dir": "b", "limit": "50"},
    )
    if response.status_code == 200:
        for event in response.json().get("chunk", []):
            if (
                event.get("sender") == medre_user
                and marker in str(event.get("content", {}).get("body", ""))
            ):
                found = event
                break
    if found:
        break
    time.sleep(2)
if found is None:
    print("LXMF ROOM LEG FAIL: no @medre event for the counterpart message")
    sys.exit(1)
envelope = (
    found.get("content", {}).get("medre", {}).get("envelope", {})
)
record = {
    "verdict": "PASS",
    "room_event_id": found.get("event_id"),
    "room_event_body": found.get("content", {}).get("body", ""),
    "envelope": envelope,
}
with open("/lab-logs/lxmf-counterpart-result.json", "w", encoding="utf-8") as handle:
    json.dump(record, handle, indent=2)
    handle.write("\n")
print(f"  medre surfaced the counterpart message: {found.get('event_id')}")
print("LXMF COUNTERPART PASS (both legs)")
PYLXMFROOM
		else
			die "lxmf counterpart never became READY (log: ${LXMF_LOG}) — run the counterpart manually with:
  docker compose --profile normal exec -T medre-normal python /opt/lab-tools/lxmf_counterpart.py --identity /data-lxmf/peer.identity --reticulum-config /data-lxmf/reticulum-peer --storage /data-lxmf/peer-router --timeout 240"
		fi
	else
		if ((WITH_MEDRE)); then
			# The meshtastic adapter arms a content-independent startup
			# packet drain (config startup_packet_drain_seconds, default
			# 15.0) on each radio session's FIRST client install, ~1s
			# after the relay process starts. Live packets delivered
			# inside the window are dropped BY DESIGN: they are
			# indistinguishable from the FROMRADIO replay backlog the
			# node empties on connect (the adapter deliberately judges
			# nothing by content there; the rxTime-freshness gate covers
			# only reconnect installs). The stress topology makes @medre
			# the OWNER of #lab-alpha-ch0, and the interop smoke asserts
			# the owner's event, so an injection landing inside the
			# window loses that event and the smoke times out:
			# 2026-12-20 stress-bringup-diag — 3/3 deterministic
			# --with-medre failures with the injection ~12.5s after
			# radio-a install (window 15.0s, ~2.7s remaining when the
			# smoke text was dropped), at BOTH core pins; the earlier
			# stress lane's pass cleared the window by less than 3s.
			# Hold the smoke until both radios' windows have provably
			# closed: relay start + install slack + window. The smoke's
			# own assertions remain the proof the relay actually relays.
			drain_window="$(sed -n 's/^[[:space:]]*startup_packet_drain_seconds:[[:space:]]*"\{0,1\}\([0-9.]\+\)"\{0,1\}[[:space:]]*$/\1/p' lab/state/config/medre-relay.yaml | head -1)"
			drain_window="${drain_window:-15.0}"
			drain_hold="$(python3 - "${drain_window}" <<'PYDRAINGATE'
import datetime
import subprocess
import sys
import time

window = float(sys.argv[1])
started_at = subprocess.check_output(
    [
        "docker",
        "inspect",
        "medre-lab-medre-relay",
        "--format",
        "{{.State.StartedAt}}",
    ],
    text=True,
).strip()
started = datetime.datetime.fromisoformat(
    started_at.replace("Z", "+00:00")
).timestamp()
# Observed process-start -> first client install lag is ~1.3s on this
# rig; 3s slack covers it and keeps the gate honest without waiting on
# the adapter's lazily-emitted window-end log lines.
remaining = (started + window + 3.0) - time.time()
print(f"{max(0.0, min(remaining, 60.0)):.1f}")
PYDRAINGATE
)"
			log "Startup drain gate: holding the smoke ${drain_hold}s (meshtastic startup packet drain window=${drain_window}s + install slack)"
			sleep "${drain_hold}"
		fi
		log "Running interop smoke (peer-a radio -> #lab-alpha-ch0 -> relay B -> Beta radio)"
		"${COMPOSE[@]}" exec -T lab-tools python /opt/lab-tools/smoke.py
		if ((WITH_MEDRE)); then
			log "Running medre bridge smoke (dual envelopes + dual radio sends, no loops)"
			"${COMPOSE[@]}" exec -T lab-tools python /opt/lab-tools/medre_smoke.py
		fi
	fi
else
	log "Skipping smoke (--skip-smoke)"
fi
# NOTE (cross-bridge loop posture): the STRESS `medre` profile maps every
# (mesh, room) pair to EXACTLY ONE bridge (relay-a owns the shared bridge
# rooms on Alpha; relay-b owns the alpha-ch0 interop leg on Beta; medre owns
# the four per-meshnet rooms), and each bridge maps at most one room per
# channel index. The ring still circulates — Beta ch0 -> #lab-alpha-ch0
# (relay-b) -> Alpha ch0 (medre TX) and back — but every return leg is
# stopped by the bridges' own-node / same-meshnet / self-echo guards, and
# medre-loop-inertness probes exactly that inertness on the rig. The old
# four-room-on-both-relays wiring (KNOWN LOOP HAZARD in lab/README.md) is
# gone under this profile; the committed default configs are untouched for
# the default profile. Bring-up leaves the relay RUNNING per the
# medre-profile contract; stop it with `docker compose --profile medre stop
# medre-relay` when mmrelay scenario throughput degrades, and start it again
# on demand. The NORMAL profile is the loop-free star: every bridge owns its
# own meshnet, so no radio TX is ever heard by another bridge.

# --- Records ----------------------------------------------------------------------------
log "Capturing bring-up logs"
"${COMPOSE[@]}" logs --no-color --timestamps >"${LOG_DIR}/bringup-${TS}.log"
for relay in "${RELAYS[@]}"; do
	docker logs "medre-lab-mmrelay-${relay}" >"${LOG_DIR}/mmrelay-${relay}-${TS}.log" 2>&1
done
if ((WITH_MEDRE)); then
	docker logs "medre-lab-medre-relay" >"${LOG_DIR}/medre-relay-${TS}.log" 2>&1
fi
if ((WITH_NORMAL)); then
	docker logs "medre-lab-medre-normal" >"${LOG_DIR}/medre-normal-${TS}.log" 2>&1
fi
echo "  logs: ${LOG_DIR}/bringup-${TS}.log (+ per-relay logs)"

MESHTASTICD_REF="$(awk '$1 == "FROM" {print $2; exit}' lab/meshtasticd/Dockerfile)"
SYNAPSE_REF="$(awk '$1 == "FROM" {print $2; exit}' lab/synapse/Dockerfile)"
# Record the running containers' image IDs as well as the declared bases. With
# --skip-build a previously built wrapper need not match the current FROM.
MESHTASTICD_IMAGE_ID="$(docker inspect --type container --format '{{.Image}}' medre-lab-mesh-a)"
SYNAPSE_IMAGE_ID="$(docker inspect --type container --format '{{.Image}}' medre-lab-synapse)"
MESHTASTICD_FIRMWARE="$(docker exec medre-lab-mesh-a meshtasticd -V 2>/dev/null | tail -1)"
cat >lab/VERSION <<EOF
# hardware-lab version record (rewritten by lab/up.sh at each bring-up)
recorded_at: $(date -u +%Y-%m-%dT%H:%M:%SZ)
mmrelay:
  checkout: ${MMRELAY_SRC}
  branch: ${BRANCH}
  head: ${HEAD_SHA}
images:
  meshtasticd_declared_base: ${MESHTASTICD_REF}
  meshtasticd_local_image_id: ${MESHTASTICD_IMAGE_ID}
  meshtasticd_firmware: ${MESHTASTICD_FIRMWARE}
  meshtasticd_fallback: meshtastic/meshtasticd@sha256:23e92b1331a3a471eaef0c63cbca4365ca40b3111a9781cfdbe5a5114e5773d4 # 2.7.26, last stable that passed the mesh probe; pin here temporarily if an alpha breaks bring-up
  synapse_declared_base: ${SYNAPSE_REF}
  synapse_local_image_id: ${SYNAPSE_IMAGE_ID}
  meshtasticd_runtime: medre-lab/meshtasticd-lab:latest (runtime user 1000:1000; declared base above, actual local image ID recorded)
  mmrelay-dev: medre-lab/mmrelay-dev:latest (built from lab/mmrelay/Dockerfile; deps baked from mmrelay pyproject ".[e2e]")
  lab-tools: medre-lab/lab-tools:latest (built from lab/tools/Dockerfile)
topology: AlphaLab = meshtasticd-a + meshtasticd-a-peer (mmrelay-a); BetaLab = meshtasticd-b + meshtasticd-b-peer (mmrelay-b)
threenode_profile: parked by owner directive (removed from compose)
EOF
if ((WITH_MEDRE)); then
	cat >>lab/VERSION <<EOF
medre_profile:
  bot: ${MEDRE_BOT_MXID}
  core: ${MEDRE_CORE_SRC} @ $(git -C "${MEDRE_CORE_SRC}" rev-parse HEAD)
  adapter_matrix: ${MEDRE_MATRIX_SRC} @ $(git -C "${MEDRE_MATRIX_SRC}" rev-parse HEAD)
  adapter_meshtastic: ${MEDRE_MESHTASTIC_SRC} @ $(git -C "${MEDRE_MESHTASTIC_SRC}" rev-parse HEAD)
  image: medre-lab/medre-dev:latest (built from lab/medre/Dockerfile; deps baked from the selected checkouts, worktrees mounted read-only)
  medre_topology: AlphaLab += meshtasticd-a-medre, BetaLab += meshtasticd-b-medre (dedicated nodes, one API client each: medre-relay)
EOF
fi
if ((WITH_NORMAL)); then
	cat >>lab/VERSION <<EOF
normal_profile:
  bot: ${MEDRE_BOT_MXID}
  core: ${MEDRE_CORE_SRC} @ $(git -C "${MEDRE_CORE_SRC}" rev-parse HEAD)
  adapter_matrix: ${MEDRE_MATRIX_SRC} @ $(git -C "${MEDRE_MATRIX_SRC}" rev-parse HEAD)
  adapter_meshtastic: ${MEDRE_MESHTASTIC_SRC} @ $(git -C "${MEDRE_MESHTASTIC_SRC}" rev-parse HEAD)
  adapter_lxmf: ${MEDRE_LXMF_SRC} @ $(git -C "${MEDRE_LXMF_SRC}" rev-parse HEAD) (READ-ONLY)
  image: medre-lab/medre-dev:latest (built from lab/medre/Dockerfile; lxmf deps baked, worktrees mounted read-only)
  normal_topology: star, loop-free: mmrelay-a on AlphaLab, mmrelay-b on BetaLab, medre-normal on its OWN MeshC/GammaLab (meshtasticd-c-medre + meshtasticd-c-peer, one API client each) + lxmf loopback leg
  shared_rooms: #lab-bridge (ch0) / #lab-bridge-ch2 (ch2); mmrelay-a/b map ONLY these two rooms in this mode
EOF
fi

write_last_bringup_record

log "Interop lab is UP"
cat <<'EOF'
  Synapse:         http://127.0.0.1:8008 (server_name lab.test)
  meshtasticd-a:   127.0.0.1:4403   meshtasticd-a-peer: 127.0.0.1:4405
  meshtasticd-b:   127.0.0.1:4404   meshtasticd-b-peer: 127.0.0.1:4406
  Runtime JSON:    lab/state/runtime.json (tokens, room IDs, node IDs)
  Scenario env:    lab/state/scenario.env (aliases, tokens, map DB paths)
  Smoke proof:     lab/logs/smoke-result.json
EOF
if ((WITH_MEDRE)); then
	cat <<'EOF'
  medre nodes:     meshtasticd-a-medre 127.0.0.1:4407, meshtasticd-b-medre 127.0.0.1:4408
  medre-relay:     @medre:lab.test (radio-a: meshtasticd-a-medre, radio-b: meshtasticd-b-medre)
  Medre map db:    medre-state volume -> /data/state/medre.sqlite (lab-tools: /state/medre/state/medre.sqlite)
  Medre smoke:     lab/logs/medre-smoke-result.json
  Loop hazard:     see lab/README.md (MEDRE bridge profile, KNOWN LOOP HAZARD)
EOF
fi
if ((WITH_NORMAL)); then
	cat <<EOF
  normal profile:  mmrelay-a on AlphaLab, mmrelay-b on BetaLab (bridge rooms only)
  medre nodes:     meshtasticd-c-medre 127.0.0.1:4409, meshtasticd-c-peer 127.0.0.1:4410
  medre-normal:    @medre:lab.test (radio-c: meshtasticd-c-medre [MeshC/GammaLab], lxmf0: loopback Reticulum)
  Medre map db:    medre-normal-state volume -> /data/state/medre.sqlite (lab-tools: /state/medre-normal/state/medre.sqlite)
  LXMF peer:       lab/state/lxmf/peer.identity -> dest ${LXMF_PEER_HASH} (counterpart: lab/tools/lxmf_counterpart.py)
  Normal smoke:    lab/logs/normal-smoke-result.json
  LXMF exchange:   lab/logs/lxmf-counterpart-${TS}.log + lab/logs/lxmf-counterpart-result.json
EOF
fi
