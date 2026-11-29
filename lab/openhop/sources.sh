# shellcheck shell=bash
# The pin names serve both Compose build labels and the named source contexts.
openhop_select_sources() {
	local selections key prefix ref source_var source_path actual_ref
	selections="$(
		python3 - "${LAB_ROOT}/sources.lock.json" <<'PY'
import json
import re
import sys
from pathlib import Path

pins = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for key, prefix in (
    ("openhop-core", "OPENHOP_CORE"),
    ("openhop-repeater", "OPENHOP_REPEATER"),
    ("medre-openhop", "MEDRE_OPENHOP"),
    ("medre-adapter-meshcore", "MEDRE_MESHCORE"),
    ("medre-adapter-meshtastic-openhop", "MEDRE_MESHTASTIC_OPENHOP"),
):
    ref = pins[key]["ref"]
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        raise SystemExit(f"{key}: expected a full commit in the source lock")
    print(key, prefix, ref)
PY
	)" || return
	while read -r key prefix ref; do
		source_var="${prefix}_SRC"
		source_path="${!source_var:-${LAB_ROOT}/sources/${key}}"
		actual_ref="$(git -C "${source_path}" rev-parse HEAD)" || return
		if [[ ${actual_ref} != "${ref}" ]]; then
			echo "ERROR: ${key} checkout differs from sources.lock.json; run medre-lab docker prepare" >&2
			return 1
		fi
		export "${source_var}=${source_path}" "${prefix}_REF=${ref}"
		echo "  ${key}: ${source_path} (${ref})"
	done <<<"${selections}"
}

openhop_build() (
	set -o pipefail
	local staging prefix source_var ref_var
	staging="$(mktemp -d)" || return
	trap 'rm -rf -- "${staging}"' EXIT
	for prefix in OPENHOP_CORE OPENHOP_REPEATER MEDRE_OPENHOP MEDRE_MESHCORE MEDRE_MESHTASTIC_OPENHOP; do
		source_var="${prefix}_SRC"
		ref_var="${prefix}_REF"
		mkdir "${staging}/${prefix}" || return
		# Git reads the named object even if a checkout moves during the build.
		git -C "${!source_var}" archive "${!ref_var}" | tar -x -C "${staging}/${prefix}" || return
		export "${source_var}=${staging}/${prefix}"
	done
	"$@"
)
