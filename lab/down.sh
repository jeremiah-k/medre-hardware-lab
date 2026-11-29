#!/usr/bin/env bash
# =============================================================================
# Stop the interop lab and guarantee a COMPLETE teardown. Standing rule (owner
# directive 2026-11-19): the rig comes fully down after every run — no running
# processes left.
#
# Plain `docker compose down` is not sufficient: a container that ignores
# SIGTERM (e.g. meshtasticd) past the stop timeout makes compose abort mid-down
# ("Network ... still in use") and leak containers/networks behind a zero exit
# code. So this script:
#   1. downs compose with a short timeout so docker escalates TERM->KILL;
#   2. force-removes any surviving project containers (bounded retry loop);
#   3. removes leftover project networks the same way;
#   4. verifies honestly: success is printed only when `docker ps -a` shows
#      zero project containers AND `docker network ls` zero project networks;
#      otherwise what remains is listed and the exit is nonzero.
# State volumes are KEPT (bring-up is resumable). To wipe state for a clean
# bring-up, use lab/reset.sh instead.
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


# Compose project name (`name:` in compose.yaml); container_name: values and
# project networks (named "medre-lab-*" plus the default "medre-lab_default")
# all share this prefix. Volumes share it too but are deliberately untouched.
PROJECT_PREFIX="medre-lab"
SWEEP_ATTEMPTS=3

log() { printf '\n=== %s ===\n' "$*"; }

# Project containers (any state) / networks by name prefix. If docker itself
# fails, the function fails so `set -e` stops the script instead of letting an
# empty listing masquerade as a clean rig.
project_containers() {
	local names
	names="$(docker ps -a --format '{{.Names}}')" || return 1
	printf '%s\n' "${names}" | grep "^${PROJECT_PREFIX}" || true
}

project_networks() {
	local names
	names="$(docker network ls --format '{{.Name}}')" || return 1
	printf '%s\n' "${names}" | grep "^${PROJECT_PREFIX}" || true
}

log "Stopping lab (compose down; 5s stop timeout, then SIGKILL)"
# Compose may still abort on a stuck resource ("Network ... still in use") or
# on unprovisioned interpolation env; tolerate any failure here — the prefix
# sweep + verification below decide the outcome and never depend on compose.
compose_rc=0
docker compose down --remove-orphans --timeout 5 || compose_rc=$?
if ((compose_rc != 0)); then
	log "compose down exited ${compose_rc}; forcing the remaining teardown"
fi

# Sweep survivors: force-remove project containers until none are listed.
# `docker rm -f` is synchronous, so each pass either clears the rig or leaves
# something the final verification will report. Names never contain spaces.
for _ in $(seq "${SWEEP_ATTEMPTS}"); do
	survivors="$(project_containers)"
	if [ -z "${survivors}" ]; then break; fi
	log "Force-removing surviving containers"
	printf '%s\n' "${survivors}"
	printf '%s\n' "${survivors}" | xargs -r docker rm -f >/dev/null || true
	sleep 1
done

# Sweep leftover networks (containers are gone, so compose/lab networks should
# detach; an external holder keeps them alive and gets reported at the end).
for _ in $(seq "${SWEEP_ATTEMPTS}"); do
	leftover="$(project_networks)"
	if [ -z "${leftover}" ]; then break; fi
	log "Removing leftover lab networks"
	printf '%s\n' "${leftover}"
	printf '%s\n' "${leftover}" | xargs -r docker network rm >/dev/null || true
	sleep 1
done

# Honest verification: the success line is only printed for a fully down rig.
remaining_containers="$(project_containers)"
remaining_networks="$(project_networks)"
if [ -n "${remaining_containers}" ] || [ -n "${remaining_networks}" ]; then
	echo "ERROR: lab teardown incomplete; rig is NOT fully down:" >&2
	if [ -n "${remaining_containers}" ]; then
		echo "Remaining containers:" >&2
		printf '%s\n' "${remaining_containers}" >&2
	fi
	if [ -n "${remaining_networks}" ]; then
		echo "Remaining networks:" >&2
		printf '%s\n' "${remaining_networks}" >&2
	fi
	exit 1
fi

echo "Lab stopped and verified down (0 project containers, 0 project networks). Volumes kept; run lab/up.sh to resume, lab/reset.sh to wipe."
