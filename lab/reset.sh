#!/usr/bin/env bash
# =============================================================================
# Wipe all hardware-lab state for a clean bring-up: stops containers, removes
# named volumes (synapse data, relay state, node DBs) and clears lab/state +
# lab/logs. Called by lab/up.sh --reset.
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


docker compose down --volumes --remove-orphans

rm -rf lab/state/config lab/state/runtime.json lab/state/scenario.env
mkdir -p lab/state/config
find lab/logs -mindepth 1 ! -name .gitkeep -delete

echo "Lab state wiped (volumes, lab/state, lab/logs)."
