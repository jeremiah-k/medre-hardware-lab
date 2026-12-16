#!/usr/bin/env bash
set -euo pipefail
umask 077

# The campaign must exercise the installed wheel and the declared pytest
# selection, not imports, plugins or extra arguments from the caller's shell.
unset PYTHONPATH PYTHONHOME PYTEST_ADDOPTS PYTEST_PLUGINS PYTEST_DISABLE_PLUGIN_AUTOLOAD

# The Session prototype lane: qualify the pinned checkout's SDK-free test
# suite offline. No Docker, no SDK, no Session network — the adapter's
# scripted fake swarm stands in for the peers (docs/session-qualification.md).

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${MEDRE_SESSION_QUALIFICATION_PYTHON:-python3}"
medre_version="0.3.9"
checkout="$root/sources/medre-adapter-session"
if (($# == 0)) || [[ $1 == --help || $1 == -h ]]; then
	echo "Usage: $0 --evidence-dir DIR [--checkout DIR] [--medre-version X.Y.Z]"
	echo "The SDK lane is a separate entry point: qualify-sdk.sh (docs/session-qualification.md)"
	exit 0
fi

args=()
while (($#)); do
	case "$1" in
	--checkout)
		if (($# < 2)); then
			echo "$1 requires a checkout directory" >&2
			exit 2
		fi
		checkout="$2"
		args+=("$1" "$2")
		shift 2
		;;
	--medre-version)
		if (($# < 2)) || [[ ! $2 =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
			echo "$1 requires a released core version" >&2
			exit 2
		fi
		medre_version="$2"
		args+=("$1" "$2")
		shift 2
		;;
	--evidence-dir)
		if (($# < 2)); then
			echo "$1 requires a directory" >&2
			exit 2
		fi
		evidence="$2"
		args+=("$1" "$2")
		shift 2
		;;
	*)
		echo "Unknown argument: $1" >&2
		exit 2
		;;
	esac
done

if [[ -z ${evidence:-} ]]; then
	echo "--evidence-dir is required" >&2
	exit 2
fi
if [[ -e $evidence ]]; then
	echo "$evidence exists; each qualification writes a fresh evidence directory" >&2
	exit 2
fi
mkdir -p "$evidence"
# The suite changes directory into the checkout, so the campaign paths
# must be absolute: resolve the fresh evidence directory up front.
evidence="$(cd "$evidence" && pwd -P)"

# The lane qualifies exactly the lock's pinned prototype revision; the
# checkout must sit on it with a clean tree.
adapter_ref="$("$python" "$root/lab/session/session_support.py" verify-checkout \
	"$root" "$checkout")"

# The campaign environment installs the released core, the adapter's own
# test pins, and the wheel built from the pinned checkout --no-deps, so no
# session-python arrives. The absence is a gate, not a hope: with the SDK
# importable the run would be the SDK lane, a different evidence class.
"$python" -m venv "$evidence/venv"
campaign_python="$evidence/venv/bin/python"
"$campaign_python" -m pip install --quiet "medre==$medre_version"
test_requirements="$("$campaign_python" "$root/lab/session/session_support.py" test-deps "$checkout")"
mapfile -t test_deps <<<"$test_requirements"
"$campaign_python" -m pip install --quiet "${test_deps[@]}"
mkdir "$evidence/dist"
"$campaign_python" -m pip wheel --no-deps --quiet --wheel-dir "$evidence/dist" \
	"$checkout" >/dev/null 2>&1
wheel="$(printf '%s\n' "$evidence"/dist/medre_adapter_session-*.whl)"
[[ -f $wheel ]] || {
	echo "the pinned checkout did not build the adapter wheel" >&2
	exit 1
}
"$campaign_python" -m pip install --quiet --no-deps "$wheel"
"$campaign_python" "$root/lab/session/session_support.py" assert-sdk-free

# The suite runs from the pinned checkout so its conftest and fake swarm
# fixtures load; the tested code is the installed wheel (provenance is
# recorded in the verdict). Offline: the fake swarm is scripted loopback
# material and the lane performs no Session network I/O.
sdk_free_args=(-m "not sdk")
set +e
(
	cd "$checkout"
	"$campaign_python" -m pytest "${sdk_free_args[@]}"
) 2>&1 | tee "$evidence/qualification.log"
pipeline_status=("${PIPESTATUS[@]}")
suite_status="${pipeline_status[0]}"
if [ "${pipeline_status[1]}" -ne 0 ]; then
	echo "Qualification log capture failed; refusing a passing verdict" >&2
	suite_status=1
fi
set -e

# The verdict may claim a pinned checkout only while the tree the suite
# ran from still matches the pin: verify again before recording.
pinned=yes
if ! "$python" "$root/lab/session/session_support.py" verify-checkout \
	"$root" "$checkout" >/dev/null 2>&1; then
	pinned=no
fi

# The verdict records the pin, the provenance-checked wheel, the installed
# versions and the runner digests; it is written even after a failed suite.
"$campaign_python" "$root/lab/session/session_support.py" write-verdict \
	--evidence-dir "$evidence" \
	--adapter-ref "$adapter_ref" \
	--medre-version "$medre_version" \
	--status "$suite_status" \
	--checkout-pinned "$pinned" \
	--wheel "$wheel"
printf 'Evidence: %s\n' "$evidence"
[ "$suite_status" -eq 0 ]
